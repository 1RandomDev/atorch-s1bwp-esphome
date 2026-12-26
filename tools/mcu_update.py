#!/usr/bin/env python3
"""Fetch Atorch S1BWP MCU firmware from the Tuya cloud and flash it through ESPHome.

  pair   Register the device with the Tuya cloud again to get new credentials.
         Needed when it was removed from the SmartLife app after the backup.
         With --product it is registered as another product, to look at its app panel.
  online Keep a paired device online, so that the app opens its panel.
  fetch  Ask the Tuya cloud for an MCU update, using the device credentials
         from 'pair' or from a flash backup of the original WiFi module firmware.
  info   Show the firmware version the MCU currently reports.
  flash  Send an MCU image to the device via the tuya_mcu_ota ESPHome component.

Requires: pip3 install bk7231tools pycryptodome requests paho-mqtt
Reading QR code images also requires: pip3 install zxing-cpp pillow
"""

import argparse
import base64
from collections.abc import Callable, Iterator
from contextlib import contextmanager
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import socket
import struct
import sys
import threading
import time
from urllib.parse import urlsplit

DEFAULT_PORT = 6054
MCU_CHANNEL = 9
APP_BROADCAST_PORT = 6669

CMD_HEARTBEAT = 0x00
CMD_PRODUCT_QUERY = 0x01
CMD_OTA_START = 0x0A
CMD_OTA_DATA = 0x0B

# Behaviour of the original module firmware
REPLY_TIMEOUT = 5.0
ATTEMPTS = 3
SETTLE_TIME = 3.0
# Reply byte of OTA_START to chunk size; everything else means 256 bytes
CHUNK_SIZES = {1: 512, 2: 1024, 3: 2048, 4: 3072, 5: 4096}
# The MCU has to report its new version within one minute
VERSION_TIMEOUT = 90.0


class UpdateError(Exception):
    pass


# --------------------------------------------------------------------------- cloud


def read_storage(dump: Path) -> dict:
    """Read the key-value storage of a flash backup."""
    from bk7231tools.analysis.kvstorage import KVStorage

    logging.getLogger().setLevel(logging.ERROR)  # hide warnings about empty keys
    found = KVStorage.find_storage(dump.read_bytes())
    if found is None:
        raise UpdateError(f"No Tuya storage found in {dump}")
    values = KVStorage.decrypt_and_unpack(found[1]).read_all_values_parsed()
    if not isinstance(values.get("gw_di"), dict) or not isinstance(values.get("gw_bi"), dict):
        raise UpdateError(f"No device identity found in {dump}")
    return values


def load_credentials(source: Path) -> dict:
    """Load cloud credentials from a file written by 'pair' or from a flash backup."""
    if source.suffix == ".json":
        return json.loads(source.read_text())
    values = read_storage(source)
    device, active = values["gw_di"], values.get("gw_ai")
    if not isinstance(active, dict) or not active.get("key"):
        raise UpdateError(
            "This backup holds no cloud credentials, it was taken while the device was not "
            "paired with the SmartLife app. Use 'pair' to get new ones."
        )
    return {
        "dev_id": device["id"],
        "sec_key": active["key"],
        "url": active["h_url"],
        "product": device["pk"],
        "mcu_version": device.get("mst_ver_0"),
    }


def encrypt_body(payload: dict, key: bytes) -> str:
    from Crypto.Cipher import AES

    nonce = os.urandom(12)
    plain = json.dumps(payload, separators=(",", ":")).encode()
    data, tag = AES.new(key, AES.MODE_GCM, nonce=nonce).encrypt_and_digest(plain)
    return "data=" + (nonce + data + tag).hex().upper()


def decrypt_result(result: str, key: bytes) -> dict:
    from Crypto.Cipher import AES

    raw = base64.b64decode(result)
    cipher = AES.new(key, AES.MODE_GCM, nonce=raw[:12])
    return json.loads(cipher.decrypt_and_verify(raw[12:-16], raw[-16:]))


def cloud_request(url: str, action: str, version: str, identity: dict, key: str, payload: dict) -> dict:
    """Call the device API; returns the decrypted answer."""
    import requests

    now = int(time.time())
    params = {"a": action, "et": "3", "t": str(now), "v": version, **identity}
    text = "".join(f"{name}={params[name]}||" for name in sorted(params)) + key
    params["sign"] = hashlib.md5(text.encode()).hexdigest()
    aes_key = key.encode()[:16]
    response = requests.post(
        url,
        params=params,
        data=encrypt_body({**payload, "t": now}, aes_key),
        headers={
            "User-Agent": "TUYA_IOT_SDK",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        },
        timeout=15,
    )
    response.raise_for_status()
    answer = response.json()
    if isinstance(answer.get("result"), str):
        answer = decrypt_result(answer["result"], aes_key)
    return answer


def report_mcu_version(creds: dict, version: str) -> None:
    """Tell the cloud which firmware version the MCU runs; it offers updates based on that."""
    modules = [{"otaChannel": MCU_CHANNEL, "softVer": version}]
    answer = cloud_request(
        creds["url"],
        "tuya.device.versions.update",
        "4.1",
        {"devId": creds["dev_id"]},
        creds["sec_key"],
        {"versions": json.dumps(modules, separators=(",", ":"))},
    )
    if not answer.get("success"):
        raise UpdateError(f"Version report failed: {answer.get('errorCode')} ({answer.get('errorMsg')})")


def query_update(creds: dict) -> dict | None:
    """Return the update the cloud offers for the MCU, or None."""
    answer = cloud_request(
        creds["url"],
        "tuya.device.upgrade.get",
        "4.4",
        {"devId": creds["dev_id"]},
        creds["sec_key"],
        {"type": MCU_CHANNEL},
    )
    if not answer.get("success"):
        raise UpdateError(
            f"Tuya cloud refused the request: {answer.get('errorCode')} ({answer.get('errorMsg')}). "
            "The credentials become invalid when the device is removed from the app or paired "
            "again. Use 'pair' to get new ones."
        )
    return answer.get("result") or None


@contextmanager
def online(creds: dict, on_message: Callable[[], None]) -> Iterator[None]:
    """Keep the device online at the Tuya cloud; on_message is called for every message."""
    import paho.mqtt.client as mqtt

    host = re.sub(r"^a", "m", urlsplit(creds["url"]).hostname)
    dev_id = creds["dev_id"]
    answered = threading.Event()
    refused = []

    def on_connect(client, userdata, flags, reason, properties):
        if reason.is_failure:
            refused.append(str(reason))
        else:
            client.subscribe(f"smart/device/in/{dev_id}", qos=1)
        answered.set()

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=dev_id)
    client.username_pw_set(dev_id, hashlib.md5(creds["sec_key"].encode()).hexdigest()[8:24])
    client.tls_set()
    client.on_connect = on_connect
    client.on_message = lambda client, userdata, message: on_message()
    client.connect(host, 8883, keepalive=60)
    client.loop_start()
    try:
        if not answered.wait(15) or refused:
            raise UpdateError(f"Could not go online at {host}: {refused[0] if refused else 'no answer'}")
        yield
    finally:
        client.disconnect()
        client.loop_stop()


def wait_for_update(creds: dict, timeout: float = 600) -> dict | None:
    """Stay online as the device until the user starts the update in the app.

    The cloud offers regular updates only after they were started in the app, which needs the
    device to be online. It then sends a command over MQTT. Its content is not needed, every
    message just triggers another query.
    """
    wake = threading.Event()
    with online(creds, wake.set):
        print("The device is online now. Open it in the app, go to the device settings (pencil icon),")
        print("then 'Device update', and start the update. Waiting up to 10 minutes...")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            wake.clear()
            if (update := query_update(creds)) is not None:
                return update
            wake.wait(10)
        return None


def stay_online(args: argparse.Namespace) -> None:
    creds = load_credentials(args.source)
    with online(creds, lambda: print("Received a message from the cloud")):
        print(f"Product {creds['product']} is online now, open it in the app. Press Ctrl+C to stop.")
        print("No values are sent, so the app shows none and does not confirm changed settings.")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            print("\nOffline")


def parse_token(text: str) -> tuple[str, str]:
    """Split a pairing token, or the QR code content holding one, into region and token."""
    text = text.strip()
    if text.startswith("{"):
        try:
            text = str(json.loads(text)["t"])
        except (ValueError, KeyError) as err:
            raise UpdateError("The QR code content holds no pairing token") from err
    # Region (2), token (8), registration key (4)
    if not re.fullmatch(r"[A-Z]{2}[0-9A-Za-z_-]{12}", text):
        raise UpdateError("This is not a pairing token, expected 14 characters like EUxxxxxxxxxxxx")
    return text[:2], text[2:10]


def read_qr_code(path: Path) -> str:
    from PIL import Image
    import zxingcpp

    for code in zxingcpp.read_barcodes(Image.open(path)):
        if code.text.startswith("{"):
            return code.text
    raise UpdateError(f"No pairing QR code found in {path}")


def parse_app_broadcast(data: bytes) -> str | None:
    """Extract the token from an unencrypted pairing packet of the app."""
    if len(data) < 24 or data[:4] != b"\x00\x00\x55\xaa":
        return None
    length = struct.unpack_from(">I", data, 12)[0]
    try:
        return str(json.loads(data[16 : 16 + length - 8])["token"])
    except (ValueError, KeyError, TypeError):
        return None


def wait_for_app_token(timeout: float = 600) -> str:
    """Wait for the token that the app broadcasts when pairing a device in AP mode."""
    print(f"Waiting for the pairing broadcast of the app on UDP port {APP_BROADCAST_PORT}...")
    deadline = time.monotonic() + timeout
    warned = False
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("", APP_BROADCAST_PORT))
        while (remaining := deadline - time.monotonic()) > 0:
            sock.settimeout(remaining)
            try:
                data, _ = sock.recvfrom(2048)
            except TimeoutError:
                break
            if (token := parse_app_broadcast(data)) is not None:
                return token
            if not warned:
                print("Received a packet without a readable token. If nothing else happens, use --qr instead.")
                warned = True
    raise UpdateError("No token received")


def activate(values: dict, url: str, token: str, other_product: bool = False) -> dict:
    """Register the device like the original module firmware does after pairing."""
    device, factory = values["gw_di"], values["gw_bi"]
    modules = [{"otaChannel": MCU_CHANNEL, "softVer": device["mst_ver_0"], "online": True}]
    answer = {}
    # The firmware key in the backup belongs to the original product, so for another one
    # identify by product key first
    for firmware_key in (False, True) if other_product else (True, False):
        options = {"isFK": firmware_key, "otaChannel": 0}
        payload = {
            "token": token,
            "softVer": device["swv"],
            "productKey": device["pk"],
            "protocolVer": device["pv"],
            "baselineVer": device["bv"],
            "productKeyStr": device["firmk"],
            "modules": json.dumps(modules, separators=(",", ":")),
            "cadVer": device["cadv"],
            "cdVer": device["cdv"],
            "options": json.dumps(options, separators=(",", ":")),
        }
        answer = cloud_request(
            url, "tuya.device.active", "4.4", {"uuid": factory["uuid"]}, factory["auth_key"], payload
        )
        if answer.get("success"):
            return answer["result"]
        if answer.get("errorCode") not in ("FIRMWARE_NOT_MATCH", "APP_PRODUCT_UNSUPPORT", "NOT_EXISTS"):
            break
    hint = " The token has expired, get a new one." if answer.get("errorCode") == "EXPIRE" else ""
    raise UpdateError(f"Pairing failed: {answer.get('errorCode')} ({answer.get('errorMsg')}).{hint}")


def print_datapoints(schema: str | list | None) -> None:
    """List the datapoints of the product, as defined by the manufacturer in the cloud."""
    try:
        points = json.loads(schema) if isinstance(schema, str) else schema
        rows = [
            (p["id"], p.get("mode", ""), p.get("type", ""), json.dumps(p.get("property", {}), ensure_ascii=False))
            for p in points
        ]
    except (ValueError, KeyError, TypeError, AttributeError):
        print("The cloud sent no readable datapoint list.")
        return
    print("Datapoints of this product (id, mode, type, properties):")
    for number, mode, kind, properties in rows:
        print(f"  {number:>4} {mode:<3} {kind:<7} {properties}")


def pair(args: argparse.Namespace) -> None:
    values = read_storage(args.dump)
    device = values["gw_di"]
    other_product = args.product is not None and args.product != device["pk"]
    if other_product:
        device["pk"] = args.product
    if args.mcu_version:
        device["mst_ver_0"] = args.mcu_version
    active, network = values.get("gw_ai"), values.get("gw_wsm")
    url = args.url or (active.get("h_url") if isinstance(active, dict) else None)
    if not url:
        raise UpdateError("This backup holds no server address. Use a backup of the paired device, or --url.")
    if args.output.exists() and not args.force:
        raise UpdateError(f"{args.output} exists already, use --force to pair again")

    region, token = parse_token(args.token or (read_qr_code(args.qr) if args.qr else wait_for_app_token()))
    old_region = network.get("region") if isinstance(network, dict) else None
    if not args.url and old_region != region:
        raise UpdateError(f"The app account is in region {region}, but the backup is from region {old_region}")

    result = activate(values, url, token, other_product)
    creds = {
        "dev_id": result["devId"],
        "sec_key": result["secKey"],
        "url": url,
        "product": device["pk"],
        "mcu_version": device["mst_ver_0"],
        "local_key": result.get("localKey"),
        "schema": result.get("schema"),
    }
    # Readable by the owner only, the file gives access to the device's cloud identity
    args.output.unlink(missing_ok=True)
    with os.fdopen(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
        json.dump(creds, file, indent=2)
    print(f"Pairing successful, credentials saved to {args.output}")
    if other_product:
        print_datapoints(creds["schema"])
        print("Use 'online' with this file, then open the device in the app.")
    else:
        print("Keep the device in the app until the update is downloaded.")


def fetch(args: argparse.Namespace) -> None:
    creds = load_credentials(args.source)
    print(f"Product {creds['product']}")
    if args.report_version:
        report_mcu_version(creds, args.report_version)
        print(f"Reported MCU version {args.report_version} to the Tuya cloud")
    update = query_update(creds)
    if update is None and args.wait:
        update = wait_for_update(creds)
    if update is None:
        print("The Tuya cloud offers no MCU update.")
        if not args.wait:
            print("Regular updates have to be started in the app first, use --wait for that.")
        if not args.report_version:
            print("The cloud knows the version reported at pairing, use --report-version to report an older one.")
        return
    url = next((update[k] for k in ("httpsUrl", "cdnUrl", "url") if update.get(k)), None)
    version = str(update.get("version", ""))
    print(f"MCU update available: version {version}, {update.get('size')} bytes")
    print(f"URL: {url}")
    if url is None:
        raise UpdateError(f"No download URL in the answer, fields: {', '.join(sorted(update))}")
    if not re.fullmatch(r"[0-9A-Za-z._-]+", version):
        raise UpdateError(f"Unexpected version string {version!r}")
    if args.check_only:
        return

    import requests

    response = requests.get(url, timeout=60)
    response.raise_for_status()
    image = response.content
    info = {
        "version": version,
        "product": creds["product"],
        "size": int(update.get("size") or len(image)),
        "md5": (update.get("md5") or hashlib.md5(image).hexdigest()).lower(),
    }
    check_image(image, info)
    if not update.get("md5"):
        print("Warning: the cloud sent no MD5, only the size could be checked.")
    args.output.mkdir(parents=True, exist_ok=True)
    path = args.output / f"mcu_{creds['product']}_{version}.bin"
    path.write_bytes(image)
    path.with_suffix(".json").write_text(json.dumps(info, indent=2) + "\n")
    print(f"Saved {path}")


def check_image(image: bytes, info: dict) -> None:
    if len(image) != info["size"]:
        raise UpdateError(f"Image has {len(image)} bytes, expected {info['size']}")
    if hashlib.md5(image).hexdigest() != info["md5"]:
        raise UpdateError("MD5 of the image does not match")


# -------------------------------------------------------------------------- device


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

    def _next_frame(self) -> tuple[int, int, bytes] | None:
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
            return frame[2], frame[3], frame[6:-1]

    def receive(self, command: int, timeout: float) -> tuple[int, bytes] | None:
        """Wait for a frame; returns (protocol version, payload), None on timeout."""
        deadline = time.monotonic() + timeout
        while True:
            while (frame := self._next_frame()) is not None:
                if frame[1] == command:
                    return frame[0], frame[2]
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

    def request(self, command: int, payload: bytes = b"") -> tuple[int, bytes]:
        for _ in range(ATTEMPTS):
            self.send(command, payload)
            if (reply := self.receive(command, REPLY_TIMEOUT)) is not None:
                return reply
        raise UpdateError(f"The MCU did not answer command 0x{command:02X}")

    def product(self) -> dict:
        version, payload = self.request(CMD_PRODUCT_QUERY)
        return parse_product(payload) | {"protocol": version}


def parse_product(payload: bytes) -> dict:
    try:
        info = json.loads(payload)
        return {"p": str(info["p"]), "v": str(info["v"])}
    except (ValueError, KeyError, TypeError) as err:
        raise UpdateError(f"Unexpected product information: {payload!r}") from err


def transfer(link: McuLink, image: bytes) -> None:
    version, payload = link.request(CMD_OTA_START, struct.pack(">I", len(image)))
    chunk_size = CHUNK_SIZES.get(payload[0], 256) if payload else 256
    # MCUs with protocol version 0 use 2 byte offsets
    offset_format = ">H" if version == 0 else ">I"
    print(f"MCU accepted the update, protocol version {version}, {chunk_size} byte chunks")

    for offset in range(0, len(image), chunk_size):
        chunk = image[offset : offset + chunk_size]
        link.request(CMD_OTA_DATA, struct.pack(offset_format, offset) + chunk)
        done = offset + len(chunk)
        print(f"\r{done}/{len(image)} bytes ({100 * done // len(image)} %)", end="", flush=True)
    print()
    # An empty chunk at the end of the file finishes the transfer; the MCU need not answer
    link.send(CMD_OTA_DATA, struct.pack(offset_format, len(image)))


def wait_for_version(link: McuLink, old: str, expected: str | None) -> str:
    """Poll the MCU until it reports a new version."""
    deadline = time.monotonic() + VERSION_TIMEOUT
    version = None
    while time.monotonic() < deadline:
        link.send(CMD_HEARTBEAT)
        link.send(CMD_PRODUCT_QUERY)
        reply = link.receive(CMD_PRODUCT_QUERY, 3.0)
        if reply is None:
            continue
        try:
            version = parse_product(reply[1])["v"]
        except UpdateError:
            continue
        if version == expected or (expected is None and version != old):
            return version
        time.sleep(2)
    if version is None:
        raise UpdateError("The MCU does not answer after the update")
    raise UpdateError(f"The MCU still reports version {version}" + (f", expected {expected}" if expected else ""))


def show_info(args: argparse.Namespace) -> None:
    link = McuLink(args.host, args.port)
    try:
        info = link.product()
        print(f"Product {info['p']}, MCU version {info['v']}")
    finally:
        link.close()


def flash(args: argparse.Namespace) -> None:
    image = args.image.read_bytes()
    if not image:
        raise UpdateError("The image is empty")
    meta_path = args.image.with_suffix(".json")
    meta = json.loads(meta_path.read_text()) if meta_path.is_file() else None
    if meta is not None:
        check_image(image, meta)
        print(f"Image: version {meta['version']}, {len(image)} bytes, MD5 ok")
    elif not args.force:
        raise UpdateError(f"{meta_path} is missing, the image cannot be checked. Use --force to flash it anyway.")

    link = McuLink(args.host, args.port)
    try:
        info = link.product()
        print(f"Device: product {info['p']}, MCU version {info['v']}")
        if info["protocol"] == 0 and len(image) > 0xFFFF:
            raise UpdateError("The image is too large for the protocol version of this MCU")
        if meta is not None and not args.force:
            if info["p"] != meta["product"]:
                raise UpdateError(f"The image is for product {meta['product']}")
            if info["v"] == meta["version"]:
                print("This version is already installed.")
                return
        if not args.yes:
            print("The relay may switch while the MCU restarts. Do not cut the power during the update.")
            if input("Type 'yes' to flash the MCU: ").strip().lower() != "yes":
                raise UpdateError("Cancelled")
        transfer(link, image)
        print("Transfer complete, waiting for the MCU to restart...")
        time.sleep(SETTLE_TIME)
        version = wait_for_version(link, info["v"], meta["version"] if meta else None)
        print(f"Update successful, the MCU now runs version {version}")
    finally:
        link.close()


def product_key(text: str) -> str:
    if not re.fullmatch(r"[0-9a-z]{16}", text):
        raise argparse.ArgumentTypeError("expected 16 lower case letters and digits")
    return text


def version_number(text: str) -> str:
    if not re.fullmatch(r"\d{1,3}\.\d{1,3}\.\d{1,3}", text):
        raise argparse.ArgumentTypeError("expected a version like 1.0.0")
    return text


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(required=True, metavar="command")

    cmd = commands.add_parser("pair", help="get new cloud credentials with a pairing token of the app")
    cmd.add_argument("dump", type=Path, help="flash backup of the original firmware")
    source = cmd.add_mutually_exclusive_group()
    source.add_argument("--qr", type=Path, help="screenshot of the camera pairing QR code")
    source.add_argument("--token", help="pairing token or content of the QR code (default: listen for the app)")
    cmd.add_argument("--url", help="server address, if it is not in the backup")
    cmd.add_argument(
        "--product",
        type=product_key,
        help="register as this product instead of the one in the backup; replaces its entry in the app",
    )
    cmd.add_argument("--mcu-version", type=version_number, metavar="X.Y.Z", help="MCU version to register with")
    cmd.add_argument("-o", "--output", type=Path, default=Path("mcu_credentials.json"))
    cmd.add_argument("--force", action="store_true", help="overwrite existing credentials")
    cmd.set_defaults(func=pair)

    cmd = commands.add_parser("online", help="keep a paired device online to use its panel in the app")
    cmd.add_argument("source", type=Path, help="file saved by 'pair'")
    cmd.set_defaults(func=stay_online)

    cmd = commands.add_parser("fetch", help="download the MCU update from the Tuya cloud")
    cmd.add_argument("source", type=Path, help="file saved by 'pair', or a flash backup of the paired device")
    cmd.add_argument("-o", "--output", type=Path, default=Path("."), help="target directory")
    cmd.add_argument(
        "-w", "--wait", action="store_true", help="go online as the device and wait for the update to be started in the app"
    )
    cmd.add_argument(
        "--report-version",
        type=version_number,
        metavar="X.Y.Z",
        help="report this MCU version to the cloud first, an older one makes it offer the latest update",
    )
    cmd.add_argument("-n", "--check-only", action="store_true", help="only show the update, do not download")
    cmd.set_defaults(func=fetch)

    for name, func, text in (
        ("info", show_info, "show the MCU version"),
        ("flash", flash, "flash an MCU image"),
    ):
        cmd = commands.add_parser(name, help=text)
        cmd.add_argument("host", help="host name or IP address of the ESPHome device")
        cmd.add_argument("-p", "--port", type=int, default=DEFAULT_PORT)
        cmd.set_defaults(func=func)
    cmd.add_argument("image", type=Path, help="image saved by 'fetch'")
    cmd.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    cmd.add_argument("--force", action="store_true", help="skip the metadata, product and version checks")

    args = parser.parse_args()
    try:
        args.func(args)
    except (UpdateError, OSError) as err:
        print(f"\nError: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
