# uses the psf/black style

import errno
import io
import json
import os
import struct
import tempfile
import unittest
from unittest import mock

from PIL import Image

from liquidctl.driver.msi_p13 import (
    MpgCoreliquidP13,
    _AUTH_HEADER_MAGIC,
    _AUTH_VERIFY_MAGIC,
    _DEFAULT_RESOLUTION,
    _DEGREE_WIRE_OFFSET,
    _FRAME_HEADER_MAGIC,
    _MIN_BRIGHTNESS,
    _PUBLIC_KEY_PEM,
    _STATIC_FRAME_REPEATS,
    _byprotocol_decode,
    _byprotocol_encode,
    _parse_rsa_public_key,
    _pkcs1_v15_decrypt,
    _pkcs1_v15_encrypt,
)
from liquidctl.error import NotSupportedByDevice, Timeout

from _testutils import MockHidapiDevice, Report


class _MockBulkDevice:
    def __init__(self, vendor_params=None):
        self.vendor_params = vendor_params if vendor_params is not None else bytes(0x100)
        self.writes = []
        self.ctrl_transfers = []
        self.reads = []
        self.read_hook = None
        self.write_hook = None
        self.closed = False

    def ctrl_transfer(
        self, bmRequestType, bRequest, wValue=0, wIndex=0, data_or_wLength=None, timeout=None
    ):
        self.ctrl_transfers.append((bmRequestType, bRequest, wValue, wIndex, data_or_wLength))
        if bmRequestType == 0xC0:
            return list(self.vendor_params)
        return None

    def write(self, endpoint, data, timeout=None):
        if self.write_hook is not None:
            self.write_hook(endpoint, bytes(data))
        self.writes.append((endpoint, bytes(data)))

    def read(self, endpoint, length, timeout=None):
        self.reads.append((endpoint, length))
        if self.read_hook is not None:
            return self.read_hook()
        return [0] * length

    def close(self):
        self.closed = True


def _vendor_params(proto=5, encode_type=16, resolution=(480, 480), fps=60):
    params = bytearray(0x100)
    struct.pack_into("<8H", params, 0, proto, 0x0080, encode_type, 0, 1, *resolution, fps)
    return bytes(params)


def _hid_device():
    return MockHidapiDevice(vendor_id=0x33C3, product_id=0x0E02, serial_number="P13")


def _preload_conn(dev, body=None):
    payload = b"HTTP/1.1 200 OK\r\n\r\n"
    if body is not None:
        payload += json.dumps(body).encode("utf-8")
    dev.preload_read(Report(0, _byprotocol_encode(payload)))


def _decode_hid_writes(dev):
    payloads = []
    for report in dev.sent:
        raw = bytes([report.number]) + bytes(report.data)
        if raw[:1] == b"\x00":
            raw = raw[1:]
        payloads.append(_byprotocol_decode(raw.rstrip(b"\x00")))
    return payloads


def _hid_writes(dev):
    return [payload.decode("utf-8") for payload in _decode_hid_writes(dev)]


class _ByProtocolTestCase(unittest.TestCase):
    def test_roundtrip_plain(self):
        payload = b"POST conn 1\r\n\r\n"
        self.assertEqual(_byprotocol_decode(_byprotocol_encode(payload)), payload)

    def test_roundtrip_with_escapes(self):
        payload = bytes([0x5A, 0x5B, 0x00, 0x5A, 0x5B, 0xFF])
        self.assertEqual(_byprotocol_decode(_byprotocol_encode(payload)), payload)

    def test_frame_layout(self):
        payload = b"abc"
        frame = _byprotocol_encode(payload)
        self.assertEqual(frame[0], 0x5A)
        self.assertEqual(frame[-1], 0x5A)
        # unstuffed inner length is len(payload) + 5, no escapes here
        self.assertEqual(int.from_bytes(frame[1:3], "big"), len(payload) + 5)
        self.assertEqual(frame[3:-2], payload)
        self.assertEqual(frame[-2], sum(frame[1:3] + payload) & 0xFF)

    def test_escapes_start_byte(self):
        frame = _byprotocol_encode(b"\x5a")
        self.assertIn(bytes([0x5B, 0x01]), frame)

    def test_bad_checksum(self):
        frame = bytearray(_byprotocol_encode(b"abc"))
        frame[-2] ^= 0xFF
        with self.assertRaises(ValueError):
            _byprotocol_decode(bytes(frame))

    def test_bad_length(self):
        frame = bytearray(_byprotocol_encode(b"abc"))
        frame[1:3] = (99).to_bytes(2, "big")
        with self.assertRaises(ValueError):
            _byprotocol_decode(bytes(frame))

    def test_missing_end_byte(self):
        with self.assertRaises(ValueError):
            _byprotocol_decode(_byprotocol_encode(b"abc")[:-1])

    def test_no_start_byte(self):
        with self.assertRaises(ValueError):
            _byprotocol_decode(b"\x00\x01\x02")


class _CryptoTestCase(unittest.TestCase):
    def test_parse_embedded_key(self):
        n, e = _parse_rsa_public_key(_PUBLIC_KEY_PEM)
        self.assertEqual(e, 65537)
        self.assertEqual(n.bit_length(), 2048)

    def test_encrypt_decrypt_roundtrip(self):
        # e == 1 makes the (otherwise one-way) public operation invertible, so
        # the padding and separator handling of both helpers can be checked.
        n = 2**2047 + 1
        e = 1
        message = b"hello"
        k = (n.bit_length() + 7) // 8
        ciphertext = _pkcs1_v15_encrypt(message, n, e)
        self.assertEqual(len(ciphertext), k)
        recovered = _pkcs1_v15_decrypt(ciphertext, n, e)
        self.assertEqual(recovered, message)

    def test_decrypt_rejects_bad_padding(self):
        n = 2**2047 + 1
        e = 1
        k = (n.bit_length() + 7) // 8
        with self.assertRaises(ValueError):
            _pkcs1_v15_decrypt(b"\x00" * k, n, e)

    def test_encrypt_rejects_too_long_message(self):
        n = 2**1024 + 1
        with self.assertRaises(ValueError):
            _pkcs1_v15_encrypt(b"x" * 200, n, 65537)


class _DriverTestCase(unittest.TestCase):
    def setUp(self):
        self.device = _hid_device()
        self.bulk = _MockBulkDevice(vendor_params=_vendor_params())
        self.driver = MpgCoreliquidP13(self.device, "MSI MPG Coreliquid P13", bulk_device=self.bulk)

    def _authenticate(self):
        """Answer the RSA handshake of the mock bulk device."""
        self.bulk.read_hook = lambda: list(self._challenge)
        patcher = mock.patch.object(MpgCoreliquidP13, "_authenticate_bulk", autospec=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_matches(self):
        self.assertEqual(
            MpgCoreliquidP13._MATCHES[0][:3], (0x33C3, 0x0E02, "MSI MPG Coreliquid P13")
        )

    def test_get_status_parses_body(self):
        _preload_conn(self.device, {"status": "ok", "uptime": 42})
        status = self.driver.get_status()
        self.assertIn(("status", "ok", ""), status)
        self.assertIn(("uptime", 42, ""), status)

    def test_get_status_empty_body(self):
        _preload_conn(self.device)
        self.assertEqual(self.driver.get_status(), [])

    def test_get_status_nested_json(self):
        _preload_conn(self.device, {"version": {"app": "V1.0.11"}})
        self.assertIn(("Application version", "V1.0.11", ""), self.driver.get_status())

    def test_get_status_reports_rotation_and_modes(self):
        _preload_conn(
            self.device,
            {"degree": 90, "extendedDisplay": 1, "realtimeDisplay": 0, "brightness": 80},
        )
        status = self.driver.get_status()
        self.assertIn(("Rotation", 90, "°"), status)
        self.assertIn(("Host display", "enabled", ""), status)
        self.assertIn(("Realtime display", "disabled", ""), status)
        self.assertIn(("Brightness", 80, "%"), status)

    def test_conn_message_contents(self):
        _preload_conn(self.device)
        self.driver.get_status()
        text = _hid_writes(self.device)[0]
        self.assertTrue(text.startswith("POST conn 1\r\n"))
        self.assertIn("SeqNumber=100\r\n", text)
        self.assertIn("ContentType=json\r\n", text)

    def test_brightness_writes_post_brightness_twice(self):
        self.driver.set_screen("lcd", "brightness", 73)
        writes = _hid_writes(self.device)
        self.assertEqual(len(writes), 2)
        for text in writes:
            self.assertTrue(text.startswith("POST brightness 1\r\n"))
            self.assertIn('{"value":73}', text)
            self.assertIn("ContentLength=12", text)
        self.assertEqual(self.driver.brightness, 73)

    def test_brightness_bounds(self):
        for value in (-1, 101):
            with self.assertRaises(ValueError):
                self.driver.set_screen("lcd", "brightness", value)

    def test_brightness_is_clamped_to_panel_minimum(self):
        self.driver.set_screen("lcd", "brightness", 0)
        self.assertEqual(self.driver.brightness, _MIN_BRIGHTNESS)
        self.assertIn('{{"value":{}}}'.format(_MIN_BRIGHTNESS), _hid_writes(self.device)[-1])

    def test_orientation_writes_post_rotate(self):
        for value in (0, 90, 180, 270):
            self.driver.set_screen("lcd", "orientation", value)
            writes = _hid_writes(self.device)[-2:]
            self.assertEqual(len(writes), 2)
            wire = (value + _DEGREE_WIRE_OFFSET) % 360
            for text in writes:
                self.assertTrue(text.startswith("POST rotate 1\r\n"))
                self.assertIn('{{"degree":{}}}'.format(wire), text)
            self.assertEqual(self.driver.orientation, value)

    def test_orientation_invalid(self):
        for value in (45, -90, 360):
            with self.assertRaises(ValueError):
                self.driver.set_screen("lcd", "orientation", value)

    def test_invalid_channel(self):
        with self.assertRaises(ValueError):
            self.driver.set_screen("pump", "brightness", 50)

    def test_invalid_mode(self):
        with self.assertRaises(ValueError):
            self.driver.set_screen("lcd", "gif", "file.gif")

    def test_set_screen_off_reboots_controller(self):
        self.driver.set_screen("lcd", "off", None)
        writes = _hid_writes(self.device)
        self.assertEqual(len(writes), 1)
        self.assertTrue(writes[0].startswith("POST reboot 1\r\n"))
        self.assertIn("SeqNumber=106", writes[0])
        self.assertIn('{"enable":true}', writes[0])
        self.assertIsNone(self.driver.bulk_device)

    def test_set_screen_on_claims_panel(self):
        self.driver.set_screen("lcd", "on", None)
        writes = _hid_writes(self.device)
        self.assertEqual(len(writes), 4)
        self.assertTrue(all(text.startswith("POST ") for text in writes))
        self.assertEqual(writes[0].split("\r\n")[0], "POST extendedDisplay 1")
        self.assertEqual(writes[2].split("\r\n")[0], "POST realtimeDisplay 1")
        self.assertIn("SeqNumber=112", writes[2])
        for text in writes:
            self.assertIn('{"enable":true}', text)
        self.assertEqual(self.bulk.writes, [])
        # the handoff re-enumerates the panel, so the bulk handle is dropped
        self.assertIsNone(self.driver.bulk_device)

    def _reopen_with_mock(self):
        """Pretend the panel re-enumerated and hand the same mock back."""

        def fake_open(driver):
            driver.bulk_device = self.bulk
            driver._bulk_initialized = False
            driver._authenticated = False
            return self.bulk

        return mock.patch.object(MpgCoreliquidP13, "_open_bulk", fake_open)

    def test_set_screen_static_sends_jpeg_frames(self):
        _preload_conn(self.device, {"extendedDisplay": 0})
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "image.png")
            Image.new("RGB", (100, 50), color=(255, 0, 0)).save(path)
            with (
                self._reopen_with_mock(),
                mock.patch.object(MpgCoreliquidP13, "_authenticate_bulk", autospec=True),
            ):
                self.driver.set_screen("lcd", "static", path)

        # the panel is claimed over HID before the first frame is sent
        writes = _hid_writes(self.device)
        self.assertTrue(writes[0].startswith("POST conn 1"))
        self.assertTrue(writes[1].startswith("POST extendedDisplay 1"))
        self.assertEqual([transfer[:2] for transfer in self.bulk.ctrl_transfers], [(0xC0, 0x00)])

        bulk_writes = self.bulk.writes
        self.assertEqual(len(bulk_writes), 2 * _STATIC_FRAME_REPEATS)
        for index in range(_STATIC_FRAME_REPEATS):
            header_ep, header = bulk_writes[2 * index]
            image_ep, image = bulk_writes[2 * index + 1]
            self.assertEqual(header_ep, 0x01)
            self.assertEqual(image_ep, 0x01)
            magic, length, frame_id, media_format, _zero, magic2 = struct.unpack("<IIHHII", header)
            self.assertEqual(magic, _FRAME_HEADER_MAGIC)
            self.assertEqual(magic2, _FRAME_HEADER_MAGIC)
            self.assertEqual(frame_id, index)
            self.assertEqual(media_format, 0)
            self.assertEqual(length, len(image))
            self.assertEqual(image[:2], b"\xff\xd8")
        self.assertEqual(self.driver.frame_id, _STATIC_FRAME_REPEATS)

    def test_set_screen_static_skips_handoff_when_already_claimed(self):
        _preload_conn(self.device, {"extendedDisplay": 1, "realtimeDisplay": 0})
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "image.png")
            Image.new("RGB", (10, 10), color=(0, 0, 255)).save(path)
            with mock.patch.object(MpgCoreliquidP13, "_authenticate_bulk", autospec=True):
                self.driver.set_screen("lcd", "static", path)

        writes = _hid_writes(self.device)
        self.assertTrue(all("extendedDisplay" not in text for text in writes))
        self.assertEqual(len(self.bulk.writes), 2 * _STATIC_FRAME_REPEATS)

    def test_set_screen_static_claims_when_panel_is_still_animating(self):
        _preload_conn(self.device, {"extendedDisplay": 0, "realtimeDisplay": 0})
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "image.png")
            Image.new("RGB", (10, 10), color=(0, 0, 255)).save(path)
            with (
                self._reopen_with_mock(),
                mock.patch.object(MpgCoreliquidP13, "_authenticate_bulk", autospec=True),
            ):
                self.driver.set_screen("lcd", "static", path)

        writes = _hid_writes(self.device)
        self.assertTrue(any(text.startswith("POST extendedDisplay 1") for text in writes))
        self.assertTrue(any(text.startswith("POST realtimeDisplay 1") for text in writes))
        self.assertEqual(len(self.bulk.writes), 2 * _STATIC_FRAME_REPEATS)

    def test_send_jpeg_reconnects_when_handle_goes_stale(self):
        stale = OSError(errno.ENODEV, "No such device")
        failures = {"left": 1}

        def write_hook(endpoint, data):
            if failures["left"]:
                failures["left"] -= 1
                raise stale

        self.bulk.write_hook = write_hook
        with mock.patch.object(MpgCoreliquidP13, "_reopen_bulk", autospec=True) as reopen:
            self.driver._send_jpeg(b"\xff\xd8\xff\xd9")

        reopen.assert_called_once()
        self.assertEqual(len(self.bulk.writes), 2 * _STATIC_FRAME_REPEATS)

    def test_send_jpeg_retries_after_a_transient_timeout(self):
        failures = {"left": 1}

        def write_hook(endpoint, data):
            if failures["left"]:
                failures["left"] -= 1
                raise Timeout()

        self.bulk.write_hook = write_hook
        with mock.patch.object(MpgCoreliquidP13, "_reopen_bulk", autospec=True) as reopen:
            self.driver._send_jpeg(b"\xff\xd8\xff\xd9")

        reopen.assert_called_once()
        self.assertEqual(len(self.bulk.writes), 2 * _STATIC_FRAME_REPEATS)

    def test_send_jpeg_does_not_retry_other_errors(self):
        self.bulk.write_hook = mock.Mock(side_effect=RuntimeError("boom"))
        with mock.patch.object(MpgCoreliquidP13, "_reopen_bulk", autospec=True) as reopen:
            with self.assertRaises(RuntimeError):
                self.driver._send_jpeg(b"\xff\xd8\xff\xd9")

        reopen.assert_not_called()

    def test_prepare_jpeg_center_crops(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "wide.png")
            Image.new("RGB", (200, 100), color=(0, 255, 0)).save(path)
            data = MpgCoreliquidP13._prepare_jpeg(path, (64, 64))
        with Image.open(io.BytesIO(data)) as image:
            self.assertEqual(image.size, (64, 64))
            self.assertEqual(image.format, "JPEG")

    def test_not_supported_methods(self):
        with self.assertRaises(NotSupportedByDevice):
            self.driver.set_color("lcd", "fixed", [])
        with self.assertRaises(NotSupportedByDevice):
            self.driver.set_speed_profile("pump", [])
        with self.assertRaises(NotSupportedByDevice):
            self.driver.set_fixed_speed("pump", 50)

    def test_disconnect_closes_both_devices(self):
        self.driver.disconnect()
        self.assertTrue(self.bulk.closed)


class _InitializeTestCase(unittest.TestCase):
    def setUp(self):
        self.device = _hid_device()
        self.bulk = _MockBulkDevice(vendor_params=_vendor_params(resolution=(320, 240)))
        self.driver = MpgCoreliquidP13(self.device, "MSI MPG Coreliquid P13", bulk_device=self.bulk)

    def _reopen_with_mock(self):
        """Pretend the panel re-enumerated and hand the same mock back."""

        def fake_open(driver):
            driver.bulk_device = self.bulk
            driver._bulk_initialized = False
            driver._authenticated = False
            return self.bulk

        return mock.patch.object(MpgCoreliquidP13, "_open_bulk", fake_open)

    def test_initialize_returns_status(self):
        _preload_conn(self.device, {"model": "P13"})

        captured = {}

        def fake_encrypt(message, n, e):
            captured["challenge"] = message
            return b"\x00" * 11 + message

        def fake_decrypt(ciphertext, n, e):
            return b"challenge-response"

        self.bulk.read_hook = lambda: list(captured["challenge"])

        with (
            mock.patch("liquidctl.driver.msi_p13._pkcs1_v15_encrypt", fake_encrypt),
            mock.patch("liquidctl.driver.msi_p13._pkcs1_v15_decrypt", fake_decrypt),
            self._reopen_with_mock(),
        ):
            status = self.driver.initialize()

        self.assertIn(("Model", "P13", ""), status)
        self.assertIn(("Display resolution", "320x240", ""), status)
        self.assertIn(("Display frame rate", 60, "fps"), status)
        self.assertIn(("Display protocol version", 5, ""), status)
        self.assertIn(("Display authentication", "authenticated", ""), status)
        self.assertIn((0xC0, 0x00, 0, 0, 0x100), self.bulk.ctrl_transfers)
        self.assertTrue(self.driver._authenticated)

        # the panel is claimed over HID, never with vendor control requests
        writes = _hid_writes(self.device)
        self.assertTrue(writes[1].startswith("POST extendedDisplay 1"))
        self.assertEqual([transfer[:2] for transfer in self.bulk.ctrl_transfers], [(0xC0, 0x00)])

    def test_auth_uses_a_short_challenge(self):
        captured = {}

        def fake_encrypt(message, n, e):
            captured["challenge"] = message
            return b"\x00" * 11 + message

        self.bulk.read_hook = lambda: list(captured["challenge"])
        with (
            mock.patch("liquidctl.driver.msi_p13._pkcs1_v15_encrypt", fake_encrypt),
            mock.patch("liquidctl.driver.msi_p13._pkcs1_v15_decrypt", lambda c, n, e: b"x"),
        ):
            self.driver._authenticate_bulk()

        self.assertEqual(len(captured["challenge"]), 32)
        header = struct.unpack("<IIHHII", self.bulk.writes[0][1])
        self.assertEqual(header, (_AUTH_HEADER_MAGIC, 0x100, 0, 0, 0, _AUTH_HEADER_MAGIC))
        verify = struct.unpack("<IIHHII", self.bulk.writes[2][1])
        self.assertEqual(verify, (_AUTH_VERIFY_MAGIC, 0x100, 0, 0, 0, _AUTH_VERIFY_MAGIC))

    def test_query_vendor_params_fallback_resolution(self):
        self.bulk.vendor_params = bytes(0x100)
        self.driver._query_vendor_params()
        self.assertEqual(self.driver.lcd_resolution, _DEFAULT_RESOLUTION)

    def test_query_vendor_params_reads_resolution(self):
        self.driver._query_vendor_params()
        self.assertEqual(self.driver.lcd_resolution, (320, 240))
        self.assertEqual(self.driver.protocol_version, 5)


class _UdevRulesTestCase(unittest.TestCase):
    def test_rule_present(self):
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path = os.path.join(repo, "extra", "linux", "71-liquidctl.rules")
        with open(path, encoding="utf-8") as f:
            contents = f.read()
        self.assertIn('ATTRS{idVendor}=="33c3", ATTRS{idProduct}=="0e02"', contents)


if __name__ == "__main__":
    unittest.main()
