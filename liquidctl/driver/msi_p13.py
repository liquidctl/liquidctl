"""liquidctl driver for the MSI MPG Coreliquid P13.

Supported devices:

- MSI MPG Coreliquid P13

Copyright Rewaster and contributors
SPDX-License-Identifier: GPL-3.0-or-later
"""

# uses the psf/black style

import base64
import errno
import io
import json
import logging
import random
import struct
import time

from PIL import Image

from liquidctl.driver.usb import PyUsbDevice, UsbHidDriver
from liquidctl.error import NotSupportedByDevice, Timeout
from liquidctl.util import LazyHexRepr

_LOGGER = logging.getLogger(__name__)

_VID = 0x33C3
_PID = 0x0E02

# BYProtocol framing, interface 1
_BYPROTOCOL_START = 0x5A
_BYPROTOCOL_ESCAPE = 0x5B
_BYPROTOCOL_ESCAPE_START = 0x01
_BYPROTOCOL_ESCAPE_ESCAPE = 0x02

_REPORT_LENGTH = 1024
_WRITE_LENGTH = 1 + _REPORT_LENGTH

# bulk display channel, interface 0
_BULK_OUT_EP = 0x01
_BULK_IN_EP = 0x81

_AUTH_HEADER_MAGIC = 0xA1C62B10
_AUTH_VERIFY_MAGIC = 0xA1C62B11
_FRAME_HEADER_MAGIC = 0xA1C62B01

_AUTH_CHALLENGE_LENGTH = 32

_VENDOR_PARAMS_REQUEST = 0x00
_VENDOR_PARAMS_LENGTH = 0x100

# sequence numbers used by MSI Center for each control command
_SEQ_CONN = 100
_SEQ_BRIGHTNESS = 100
_SEQ_ROTATE = 100
_SEQ_EXTENDED_DISPLAY = 110
_SEQ_REALTIME_DISPLAY = 112
_SEQ_REBOOT = 106

# the panel backlight cannot be turned back on once it has been switched off
_MIN_BRIGHTNESS = 5
_MAX_BRIGHTNESS = 100

# the firmware applies the stored Degree literally; 0 is upright on the P13
_DEGREE_WIRE_OFFSET = 0

_DEFAULT_RESOLUTION = (480, 480)
_DEFAULT_FPS = 60

# payloads are split into chunks the firmware can buffer
_MAX_TRANSFER = 4096 * 64

# a still image is latched after a few frames, sent slowly enough for the
# panel's decoder to keep up
_STATIC_FRAME_REPEATS = 6
_STATIC_FRAME_INTERVAL = 0.4

# a stale bulk handle fails with one of these after the panel re-enumerates
_STALE_HANDLE_ERRNOS = frozenset({errno.ENODEV, errno.EIO})

# how long to wait for the panel to re-enumerate after the display handoff
# (a full USB re-enumeration has been observed to take about six seconds)
_REENUMERATION_TIMEOUT = 15.0
_REENUMERATION_INTERVAL = 0.2

# the panel's display engine needs a moment after it comes back from the
# handoff reboot before it accepts frames
_POST_HANDOFF_SETTLE = 1.0

# public key extracted from the ArtInChip USB display driver
_PUBLIC_KEY_PEM = """\
-----BEGIN PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAybdtvB1uNA4XICh+xJi1
KJWO0GYal4lNiW69zSMIJFGzb2wkiFBX2txFaH5ZYh0TYdwmjzBqinzTsWhIasW3
rl9QN5cv73zFalO3J4hADXz1g7hlHVB0BKDD280NUKUGAbwDv+KMHTprs+B/T4QU
a0s4RBNnN4fMPk2H0UAWU1jKAvMYjh/YR+MLYbl04ZCLlOfX9zQjRBVan7aLARQg
v5QRahAlAoBsYK864VrBKq91lRCXt4XP5d/sDtZM7kGcpLi2i4xHtRct37M+bkZv
Lf/3aVpAVsqZy5P2NXEe6HMv4Q+YP6QKz2wuk3xWYHWFn+88ydjv394tN28rjl56
hwIDAQAB
-----END PUBLIC KEY-----
"""


def _byprotocol_encode(payload):
    """Encode ``payload`` into a stuffed BYProtocol frame."""
    payload = bytes(payload)
    length = len(payload) + 5
    len_bytes = length.to_bytes(2, "big")
    checksum = sum(len_bytes + payload) & 0xFF
    inner = len_bytes + payload + bytes([checksum])

    stuffed = bytearray()
    for byte in inner:
        if byte == _BYPROTOCOL_START:
            stuffed += bytes([_BYPROTOCOL_ESCAPE, _BYPROTOCOL_ESCAPE_START])
        elif byte == _BYPROTOCOL_ESCAPE:
            stuffed += bytes([_BYPROTOCOL_ESCAPE, _BYPROTOCOL_ESCAPE_ESCAPE])
        else:
            stuffed.append(byte)

    return bytes([_BYPROTOCOL_START]) + bytes(stuffed) + bytes([_BYPROTOCOL_START])


def _byprotocol_decode(raw):
    """Decode a stuffed BYProtocol frame into its payload."""
    raw = bytes(raw)
    try:
        start = raw.index(_BYPROTOCOL_START)
    except ValueError:
        raise ValueError("BYProtocol frame has no start byte")

    # Unstuff the inner bytes until the closing start/end byte is found.
    unstuffed = bytearray()
    i = start + 1
    while i < len(raw):
        byte = raw[i]
        if byte == _BYPROTOCOL_ESCAPE:
            if i + 1 >= len(raw):
                raise ValueError("BYProtocol frame has a truncated escape sequence")
            escape = raw[i + 1]
            if escape == _BYPROTOCOL_ESCAPE_START:
                unstuffed.append(_BYPROTOCOL_START)
            elif escape == _BYPROTOCOL_ESCAPE_ESCAPE:
                unstuffed.append(_BYPROTOCOL_ESCAPE)
            else:
                raise ValueError(f"BYProtocol frame has an unknown escape 0x{escape:02x}")
            i += 2
        elif byte == _BYPROTOCOL_START:
            break
        else:
            unstuffed.append(byte)
            i += 1
    else:
        raise ValueError("BYProtocol frame has no end byte")

    if len(unstuffed) < 3:
        raise ValueError("BYProtocol frame is too short")

    length = int.from_bytes(unstuffed[:2], "big")
    payload = bytes(unstuffed[2:-1])
    checksum = unstuffed[-1]

    if length != len(payload) + 5:
        raise ValueError(f"BYProtocol frame has a bad length ({length})")
    if checksum != sum(unstuffed[:-1]) & 0xFF:
        raise ValueError("BYProtocol frame has a bad checksum")

    return payload


def _der_read(data, offset):
    """Read a single DER TLV, returning ``(tag, value, next_offset)``."""
    if offset + 2 > len(data):
        raise ValueError("truncated DER element")
    tag = data[offset]
    length = data[offset + 1]
    offset += 2
    if length & 0x80:
        count = length & 0x7F
        if count == 0 or offset + count > len(data):
            raise ValueError("invalid DER length")
        length = int.from_bytes(data[offset : offset + count], "big")
        offset += count
    value = data[offset : offset + length]
    if len(value) != length:
        raise ValueError("truncated DER value")
    return tag, value, offset + length


def _parse_rsa_public_key(pem):
    """Parse an RSA public key PEM into ``(n, e)`` using only the stdlib."""
    lines = [line.strip() for line in pem.strip().splitlines() if "-----" not in line]
    der = base64.b64decode("".join(lines))

    tag, outer, _ = _der_read(der, 0)
    if tag != 0x30:
        raise ValueError("expected SubjectPublicKeyInfo sequence")

    # skip the AlgorithmIdentifier, then read the BIT STRING
    _, _, offset = _der_read(outer, 0)
    tag, bit_string, _ = _der_read(outer, offset)
    if tag != 0x03:
        raise ValueError("expected subjectPublicKey BIT STRING")
    if not bit_string or bit_string[0] != 0x00:
        raise ValueError("unsupported BIT STRING padding")

    tag, rsa_key, _ = _der_read(bit_string, 1)
    if tag != 0x30:
        raise ValueError("expected RSAPublicKey sequence")

    tag, modulus, offset = _der_read(rsa_key, 0)
    if tag != 0x02:
        raise ValueError("expected RSA modulus")
    tag, exponent, _ = _der_read(rsa_key, offset)
    if tag != 0x02:
        raise ValueError("expected RSA public exponent")

    n = int.from_bytes(modulus, "big")
    e = int.from_bytes(exponent, "big")
    return n, e


def _pkcs1_v15_encrypt(message, n, e):
    """PKCS#1 v1.5 type 2 public encryption."""
    message = bytes(message)
    k = (n.bit_length() + 7) // 8
    if len(message) > k - 11:
        raise ValueError("message too long for RSA key size")

    padding_length = k - 3 - len(message)
    while True:
        padding = bytes(random.SystemRandom().randrange(1, 256) for _ in range(padding_length))
        if 0 in padding:
            continue
        break

    encoded = b"\x00\x02" + padding + b"\x00" + message
    return pow(int.from_bytes(encoded, "big"), e, n).to_bytes(k, "big")


def _pkcs1_v15_decrypt(ciphertext, n, e):
    """PKCS#1 v1.5 type 1 or 2 public decryption."""
    k = (n.bit_length() + 7) // 8
    ciphertext = bytes(ciphertext)
    if len(ciphertext) != k:
        raise ValueError("ciphertext has the wrong length")

    encoded = pow(int.from_bytes(ciphertext, "big"), e, n).to_bytes(k, "big")
    if encoded[0] != 0x00 or encoded[1] not in (0x01, 0x02):
        raise ValueError("invalid PKCS#1 v1.5 encoded message")

    separator = encoded.find(b"\x00", 2)
    if separator < 0:
        raise ValueError("missing PKCS#1 v1.5 separator")
    return encoded[separator + 1 :]


class MpgCoreliquidP13(UsbHidDriver):
    """MSI MPG Coreliquid P13 driver implementation."""

    _MATCHES = [
        (_VID, _PID, "MSI MPG Coreliquid P13", {}),
    ]

    def __init__(self, device, description, bulk_device=None, **kwargs):
        super().__init__(device, description, **kwargs)

        self.bulk_device = bulk_device
        self._bulk_initialized = False
        self._authenticated = False
        self._settle_after_open = False

        self.orientation = 0
        self.brightness = _MAX_BRIGHTNESS
        self.lcd_resolution = _DEFAULT_RESOLUTION
        self.lcd_fps = _DEFAULT_FPS
        self.protocol_version = None
        self.frame_id = 0
        self._rsa_key = _parse_rsa_public_key(_PUBLIC_KEY_PEM)

    # -- connection management ------------------------------------------------

    def connect(self, **kwargs):
        """Connect to the device."""
        self.device.open()
        return self

    def disconnect(self, **kwargs):
        """Disconnect from the device."""
        try:
            self.device.close()
        except Exception:
            # the controller may have rebooted (``set lcd screen off``)
            _LOGGER.debug("could not cleanly close the control channel", exc_info=True)

        if self.bulk_device is not None:
            try:
                self.bulk_device.close()
            except Exception:
                _LOGGER.debug("could not cleanly close the bulk device", exc_info=True)
            self.bulk_device = None

        self._bulk_initialized = False
        self._authenticated = False

    # -- HID control channel (BYProtocol) -------------------------------------

    def _read_hid(self):
        data = self.device.read(_REPORT_LENGTH)
        if not data:
            return b""
        data = bytes(data)
        if data[:1] == b"\x00":
            data = data[1:]
        return _byprotocol_decode(data)

    def _write_hid(self, payload):
        frame = _byprotocol_encode(payload)
        buf = bytes([0x00]) + frame
        buf += bytes(_WRITE_LENGTH - len(buf))
        self.device.write(buf)

    def _post(self, command, body=None, seq=_SEQ_CONN):
        """Write a POST message to the HID control channel."""
        message = f"POST {command}\r\nSeqNumber={seq}\r\nContentType=json\r\n"
        if body is not None:
            message += f"ContentLength={len(body)}\r\n\r\n{body}"
        self._write_hid(message.encode("utf-8"))

    def _send_conn(self):
        self._post("conn 1", seq=_SEQ_CONN)
        # the panel may still have an ack for the previous command queued, so
        # keep reading until a response with a JSON body arrives
        last = None
        for _ in range(4):
            try:
                raw = self._read_hid()
            except Exception as exc:
                last = exc
                _LOGGER.debug("could not read the conn response: %s", exc)
                continue
            parsed = self._parse_json_body(raw)
            if parsed:
                return parsed
            last = raw
        _LOGGER.debug("no usable conn response (last: %r)", last)
        return {}

    @staticmethod
    def _parse_json_body(raw):
        if not raw:
            return {}
        _, _, body = bytes(raw).partition(b"\r\n\r\n")
        body = body.rstrip(b"\x00").strip()
        if not body:
            return {}
        try:
            parsed = json.loads(body.decode("utf-8", errors="replace"))
        except ValueError:
            _LOGGER.debug("could not parse control response body: %r", body)
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _send_brightness(self, brightness):
        body = json.dumps({"value": brightness}, separators=(",", ":"))
        # the firmware wants every brightness update twice
        self._post("brightness 1", body, _SEQ_BRIGHTNESS)
        self._post("brightness 1", body, _SEQ_BRIGHTNESS)

    def _send_rotate(self, orientation):
        degree = (orientation + _DEGREE_WIRE_OFFSET) % 360
        body = json.dumps({"degree": degree}, separators=(",", ":"))
        # the firmware wants every rotation update twice
        self._post("rotate 1", body, _SEQ_ROTATE)
        self._post("rotate 1", body, _SEQ_ROTATE)

    def _claim_host_display(self):
        """Ask the panel to show host content instead of its own animation."""
        commands = [
            ("extendedDisplay 1", _SEQ_EXTENDED_DISPLAY),
            ("realtimeDisplay 1", _SEQ_REALTIME_DISPLAY),
        ]

        body = json.dumps({"enable": True}, separators=(",", ":"))
        for command, seq in commands:
            self._post(command, body, seq)
            self._post(command, body, seq)

        # the handoff reboots the panel's USB stack, so any existing bulk
        # handle and authentication are gone
        self._invalidate_bulk()
        self._settle_after_open = True

    @staticmethod
    def _host_display_enabled(conn):
        """Whether the panel has already been taken away from its animation.

        ``realtimeDisplay`` is reset by the panel's USB reboot and is not
        needed for bulk JPEG frames, so it is not part of the check.
        """
        return bool(conn.get("extendedDisplay"))

    def _ensure_host_display(self):
        """Claim the panel, unless it already renders host content."""
        try:
            conn = self._send_conn()
        except Exception:
            _LOGGER.debug("could not read the display mode, claiming the panel", exc_info=True)
            conn = {}

        if self._host_display_enabled(conn):
            return

        self._claim_host_display()

    def _reboot_controller(self):
        """Hand the panel back to its own animation by rebooting the controller.

        Disabling host display mode directly (``extendedDisplay`` with
        ``{"enable": false}``) wedges this firmware, but a controller reboot
        resets the display mode without touching flash.  The device
        re-enumerates, so the caller has to reconnect before using it again.
        """
        self._invalidate_bulk()
        body = json.dumps({"enable": True}, separators=(",", ":"))
        self._post("reboot 1", body, _SEQ_REBOOT)

    # -- bulk display channel (ArtInChip) -------------------------------------

    def _find_bulk_device(self):
        for candidate in PyUsbDevice.enumerate(self.vendor_id, self.product_id):
            try:
                serial_number = candidate.serial_number
            except Exception:
                # the device is still coming back and does not answer string
                # descriptor requests yet
                continue
            if serial_number == self.serial_number:
                return candidate
        return None

    def _open_bulk(self):
        """Open the bulk display interface, waiting for the panel to re-enumerate."""
        deadline = time.monotonic() + _REENUMERATION_TIMEOUT
        while True:
            handle = self._find_bulk_device()
            if handle is not None:
                try:
                    handle.open()
                except OSError as exc:
                    _LOGGER.debug("could not open the bulk display interface: %s", exc)
                else:
                    self.bulk_device = handle
                    self._bulk_initialized = False
                    self._authenticated = False
                    if self._settle_after_open:
                        self._settle_after_open = False
                        time.sleep(_POST_HANDOFF_SETTLE)
                    return handle

            if time.monotonic() >= deadline:
                raise NotSupportedByDevice("Bulk display interface is not available")
            time.sleep(_REENUMERATION_INTERVAL)

    def _reopen_bulk(self):
        self._invalidate_bulk()
        return self._ensure_bulk()

    def _invalidate_bulk(self):
        if self.bulk_device is not None:
            try:
                self.bulk_device.close()
            except Exception:
                _LOGGER.debug("could not cleanly close the bulk device", exc_info=True)
            self.bulk_device = None
        self._bulk_initialized = False
        self._authenticated = False

    def _ensure_bulk(self):
        """Open (if needed) and authenticate the bulk display channel."""
        for attempt in (0, 1):
            if self.bulk_device is None:
                self._open_bulk()

            try:
                if not self._bulk_initialized:
                    self._query_vendor_params()
                    self._bulk_initialized = True

                if not self._authenticated:
                    self._authenticate_bulk()
                    self._authenticated = True
            except Exception as exc:
                if attempt or not self._is_transient(exc):
                    raise
                _LOGGER.debug("bulk display channel went away (%s), reconnecting", exc)
                self._invalidate_bulk()
                continue

            return self.bulk_device

    def _query_vendor_params(self):
        data = bytes(
            self.bulk_device.ctrl_transfer(
                0xC0, _VENDOR_PARAMS_REQUEST, 0, 0, _VENDOR_PARAMS_LENGTH
            )
        )
        _LOGGER.debug("vendor parameters: %r", LazyHexRepr(data))

        if len(data) >= 16:
            self.protocol_version, _flags, _encode, _bus, _modes, width, height, fps = (
                struct.unpack_from("<8H", data, 0)
            )
            if width and height:
                self.lcd_resolution = (width, height)
            if fps:
                self.lcd_fps = fps

        return self.protocol_version

    def _authenticate_bulk(self):
        n, e = self._rsa_key
        rng = random.SystemRandom()
        challenge = bytes(rng.getrandbits(8) for _ in range(_AUTH_CHALLENGE_LENGTH))

        self.bulk_device.write(
            _BULK_OUT_EP,
            struct.pack("<IIHHII", _AUTH_HEADER_MAGIC, 0x100, 0, 0, 0, _AUTH_HEADER_MAGIC),
        )
        self.bulk_device.write(_BULK_OUT_EP, _pkcs1_v15_encrypt(challenge, n, e))

        response = bytes(self.bulk_device.read(_BULK_IN_EP, 256))
        if response[: len(challenge)] != challenge:
            raise RuntimeError("bulk authentication failed: challenge mismatch")

        self.bulk_device.write(
            _BULK_OUT_EP,
            struct.pack("<IIHHII", _AUTH_VERIFY_MAGIC, 0x100, 0, 0, 0, _AUTH_VERIFY_MAGIC),
        )
        signed = bytes(self.bulk_device.read(_BULK_IN_EP, 256))
        self.bulk_device.write(_BULK_OUT_EP, _pkcs1_v15_decrypt(signed, n, e))

        _LOGGER.debug("bulk channel authenticated")

    def _send_frame(self, jpeg_bytes):
        header = struct.pack(
            "<IIHHII",
            _FRAME_HEADER_MAGIC,
            len(jpeg_bytes),
            self.frame_id & 0xFFFF,
            0,
            0,
            _FRAME_HEADER_MAGIC,
        )
        self.bulk_device.write(_BULK_OUT_EP, header)
        for offset in range(0, len(jpeg_bytes), _MAX_TRANSFER):
            self.bulk_device.write(_BULK_OUT_EP, jpeg_bytes[offset : offset + _MAX_TRANSFER])
        self.frame_id += 1

    @staticmethod
    def _is_stale_handle(exc):
        if getattr(exc, "errno", None) in _STALE_HANDLE_ERRNOS:
            return True
        text = str(exc).lower()
        return "no such device" in text or "disconnected" in text

    @classmethod
    def _is_transient(cls, exc):
        """Transient failures happen while the panel reboots after the handoff."""
        return cls._is_stale_handle(exc) or isinstance(exc, Timeout)

    def _send_jpeg(self, jpeg_bytes):
        """Send a JPEG frame, reconnecting once if the panel re-enumerated."""
        for attempt in (0, 1):
            try:
                for index in range(_STATIC_FRAME_REPEATS):
                    self._send_frame(jpeg_bytes)
                    if index + 1 < _STATIC_FRAME_REPEATS:
                        time.sleep(_STATIC_FRAME_INTERVAL)
                return
            except Exception as exc:
                if attempt or not self._is_transient(exc):
                    raise
                _LOGGER.debug("bulk display went away (%s), reconnecting", exc)
                self._reopen_bulk()

    @staticmethod
    def _prepare_jpeg(path, size):
        image = Image.open(path)
        image = image.convert("RGB")

        target_ratio = size[0] / size[1]
        width, height = image.size
        ratio = width / height
        if ratio > target_ratio:
            new_width = int(round(height * target_ratio))
            left = (width - new_width) // 2
            image = image.crop((left, 0, left + new_width, height))
        elif ratio < target_ratio:
            new_height = int(round(width / target_ratio))
            top = (height - new_height) // 2
            image = image.crop((0, top, width, top + new_height))

        image = image.resize(size, Image.LANCZOS)

        buffer = io.BytesIO()
        # the panel's JPEG decoder only handles baseline 4:2:0, which is what
        # Pillow's default subsampling produces
        image.save(buffer, format="JPEG", quality=90)
        return buffer.getvalue()

    # -- liquidctl API --------------------------------------------------------

    def initialize(self, **kwargs):
        """Initialize the device and claim the panel for host content."""
        status = []

        self.device.clear_enqueued_reports()
        conn = self._send_conn()
        _LOGGER.debug("control connection status: %r", conn)
        status.extend(self._status_tuples(conn))

        # the panel keeps its own animation until the host claims it
        if not self._host_display_enabled(conn):
            self._claim_host_display()

        try:
            bulk = self._ensure_bulk()
        except Exception as exc:
            _LOGGER.debug("could not initialize the bulk display channel: %s", exc)
            bulk = None

        if bulk is not None:
            status.append(("Display protocol version", self.protocol_version, ""))
            status.append(("Display resolution", "{}x{}".format(*self.lcd_resolution), ""))
            status.append(("Display frame rate", self.lcd_fps, "fps"))
            status.append(("Display authentication", "authenticated", ""))

        return status

    def get_status(self, **kwargs):
        """Get a status report."""
        conn = self._send_conn()
        return self._status_tuples(conn)

    @staticmethod
    def _status_tuples(conn):
        status = []

        for key, label in (
            ("model", "Model"),
            ("Manufacturer", "Manufacturer"),
            ("sn", "Serial number"),
            ("OS", "Firmware OS"),
        ):
            if conn.get(key) is not None:
                status.append((label, conn[key], ""))

        version = conn.get("version") or {}
        for key, label in (
            ("app", "Application version"),
            ("firmware", "Firmware version"),
            ("sdk", "SDK version"),
            ("hardware", "Hardware version"),
        ):
            if version.get(key):
                status.append((label, version[key], ""))

        if conn.get("brightness") is not None:
            status.append(("Brightness", conn["brightness"], "%"))
        if conn.get("degree") is not None:
            degree = (int(conn["degree"]) - _DEGREE_WIRE_OFFSET) % 360
            status.append(("Rotation", degree, "°"))
        if conn.get("extendedDisplay") is not None:
            host = "enabled" if conn["extendedDisplay"] else "disabled"
            status.append(("Host display", host, ""))
        if conn.get("realtimeDisplay") is not None:
            status.append(
                ("Realtime display", "enabled" if conn["realtimeDisplay"] else "disabled", "")
            )
        if conn.get("bootFinish") is not None:
            status.append(("Boot finished", conn["bootFinish"], ""))

        known = {
            "model",
            "Manufacturer",
            "sn",
            "OS",
            "version",
            "brightness",
            "degree",
            "extendedDisplay",
            "realtimeDisplay",
            "bootFinish",
        }
        for key, value in conn.items():
            if key in known:
                continue
            if isinstance(value, (dict, list)):
                value = json.dumps(value, separators=(",", ":"))
            status.append((str(key), value, ""))

        return status

    def set_screen(self, channel, mode, value, **kwargs):
        """Set the screen mode and content.

        Supported channels, modes and values:

        | Channel | Mode | Value |
        | --- | --- | --- |
        | `lcd` | `brightness` | int between `5` and `100` (%) |
        | `lcd` | `orientation` | `0`, `90`, `180` or `270` (°) |
        | `lcd` | `static` | path to an image |
        | `lcd` | `on` | — |
        | `lcd` | `off` | — |

        `off` reboots the controller, which hands the panel back to its own
        animation; the device re-enumerates and is unavailable for a few
        seconds.
        """
        if channel.lower() != "lcd":
            raise ValueError(f"Invalid channel: {channel!r}, valid: 'lcd'")

        if mode == "brightness":
            self._set_brightness(value)
        elif mode == "orientation":
            self._set_orientation(value)
        elif mode == "static":
            self._set_static(value)
        elif mode == "on":
            self._claim_host_display()
        elif mode == "off":
            self._reboot_controller()
        else:
            raise ValueError(f"Invalid mode: {mode!r}")

    def _set_brightness(self, value):
        try:
            brightness = int(value)
        except (TypeError, ValueError):
            raise ValueError(f"Invalid brightness value: {value!r}, expected an integer")

        if brightness < 0 or brightness > _MAX_BRIGHTNESS:
            raise ValueError(f"Invalid brightness value: {value!r}, expected 0..100")
        if brightness < _MIN_BRIGHTNESS:
            _LOGGER.warning(
                "brightness below %d %% switches the backlight off for good; using %d %%",
                _MIN_BRIGHTNESS,
                _MIN_BRIGHTNESS,
            )
            brightness = _MIN_BRIGHTNESS

        self.brightness = brightness
        self._send_brightness(brightness)

    def _set_orientation(self, value):
        try:
            orientation = int(value)
        except (TypeError, ValueError):
            raise ValueError(f"Invalid orientation value: {value!r}, expected 0, 90, 180 or 270")

        if orientation not in (0, 90, 180, 270):
            raise ValueError(f"Invalid orientation value: {value!r}, expected 0, 90, 180 or 270")

        self.orientation = orientation
        self._send_rotate(orientation)

    def _set_static(self, path):
        self._ensure_host_display()
        self._ensure_bulk()
        jpeg = self._prepare_jpeg(path, self.lcd_resolution)
        self._send_jpeg(jpeg)

    def set_color(self, channel, mode, colors, **kwargs):
        raise NotSupportedByDevice()

    def set_speed_profile(self, channel, profile, **kwargs):
        raise NotSupportedByDevice()

    def set_fixed_speed(self, channel, duty, **kwargs):
        raise NotSupportedByDevice()
