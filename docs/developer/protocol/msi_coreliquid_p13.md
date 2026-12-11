# MSI MPG Coreliquid P13 LCD protocol

## Compatible devices

| Device Name | USB ID | Interfaces |
| ----------- | ------ | ---------- |
| MSI MPG Coreliquid P13 | `33c3:0e02` | 0: ArtInChip USB display, 1: HID control |

The cooler is a composite USB device.  Only the 480×480 LCD is controlled over
USB: the pump and the fans are wired to the motherboard headers, and the pump
lighting is driven from the motherboard ARGB header.

Unless stated otherwise, multi-byte numbers are little-endian.

## Interface 1: HID control channel

The control channel uses 1025-byte HID reports: report ID `0x00` followed by
1024 bytes of data.  Requests are ASCII `POST` messages wrapped in a framed,
stuffed protocol ("BYProtocol").

### BYProtocol framing

```
5A | length (u16, big-endian) | message | checksum (u8) | 5A
```

- `length` is the size of the whole unescaped frame, including both `5A` bytes
  and the checksum.
- `checksum` is the sum of the two length bytes and the message bytes, modulo
  256.
- Everything between the delimiters is escaped: `5A` → `5B 01`, `5B` → `5B 02`.

### Requests and responses

```
POST <command> 1\r\n
SeqNumber=<n>\r\n
ContentType=json\r\n
ContentLength=<body length>\r\n
\r\n
<json body>
```

Without a body the request ends after `ContentType=json` (no blank line).  A
response is `1 200\r\nAckNumber=<n+1>\r\n`, optionally followed by
`ContentType=json`, `ContentLength=` and a JSON body after a blank line.

Most commands are sent twice, fire-and-forget; `conn` is sent once and its
response is read.

### Commands

| Command | SeqNumber | Body | Notes |
| ------- | --------- | ---- | ----- |
| `conn 1` | 100 | none | Returns the status JSON below. |
| `brightness 1` | 100 | `{"value":0..100}` | Backlight.  `0` switches it off permanently. |
| `rotate 1` | 100 | `{"degree":0…270}` | Applied literally; `0` is upright. |
| `extendedDisplay 1` | 110 | `{"enable":true}` | Claims the panel for host frames. |
| `realtimeDisplay 1` | 112 | `{"enable":true}` | Sent with the claim; the bulk path does not need it. |
| `reboot 1` | 106 | `{"enable":true}` | Reboots the controller and returns the panel to its own animation. |
| `transport 1` / `transported 1` | 102 / 104 | file metadata | Uploads a file to the panel flash; unused. |
| `upgrade 1` | 108 | `{"enable":true}` | Firmware upgrade; never send. |

`extendedDisplay` only has to be sent while the panel is still showing its own
animation; it stays set across USB re-enumerations.  **Never send
`{"enable":false}`**: on this firmware it wedges the control and display
channels until the cooler is fully powered down.  `reboot` is the safe way to
hand the panel back.

### `conn` response

```json
{"OS":"RTOS","Manufacturer":"MSI","model":"MPG CORELIQUID P13 Series",
 "version":{"app":"V1.0.11","firmware":"P13_20251204v01","sdk":"V1.2.0","hardware":"V2.0"},
 "brightness":100,"degree":0,"sn":"…","bootFinish":1,
 "realtimeDisplay":0,"extendedDisplay":1}
```

## Interface 0: ArtInChip display channel

The display interface has a bulk OUT endpoint `0x01` and a bulk IN endpoint
`0x81`.  JPEG frames are only accepted after an RSA-2048 challenge/response.

### Device parameters

Vendor control request: `bmRequestType=0xC0`, `bRequest=0`, `wValue=0`,
`wIndex=0`, 256 bytes.

| Offset | Type | Description |
| ------ | ---- | ----------- |
| 0 | u16 | Protocol version (5 on the P13) |
| 2 | u16 | Flags (`0x0080` on the P13) |
| 4 | u16 | Encoding type (16) |
| 6 | u16 | Bus |
| 8 | u16 | Modes |
| 10 | u16 | Width (480) |
| 12 | u16 | Height (480) |
| 14 | u16 | Frame rate (60) |

The first 160 bytes also contain the panel EDID; bytes 144..160 carry a
trailer whose byte 8 is `0xB4`.

### Message header

Every bulk message except the final handshake block is preceded by a 20-byte
header:

```
00  u32  magic = 0xA1C62B00 | kind
04  u32  payload length
08  u16  sequence number (frames only)
0A  u16  flags (0x0010 for frames in MSI's driver; 0 is also accepted)
0C  u32  reserved, zero
10  u32  magic repeated
```

| Kind | Magic | Description |
| ---- | ----- | ----------- |
| `0x01` | `0xA1C62B01` | JPEG frame |
| `0x10` | `0xA1C62B10` | Auth step 1: RSA-encrypted host challenge |
| `0x11` | `0xA1C62B11` | Auth step 2: request the device's challenge |

### RSA authentication

The host only needs the device's public key, which is embedded in ArtInChip's
driver (`e = 65537`); the same key is used by all P13s.

1. Generate a random challenge (MSI uses 1..245 alphanumeric characters; the
   driver uses 32 random bytes).
2. Send the auth-1 header with length 256, then the challenge encrypted with
   PKCS#1 v1.5 block type 2 (256 bytes).
3. Read the plain challenge echoed back by the device.  The echo must be read
   before anything else is sent, and any stale bulk IN data should be drained
   first, or the device NAKs subsequent OUT transfers.
4. Send the auth-2 header with length 256 (no payload).
5. Read the device's 256-byte signature.  Apply the public key, check the
   `00 01 FF … FF 00` type-1 padding and send the recovered payload back as a
   raw bulk write (no header).

### Frames

After a frame header, send the JPEG bytes split into chunks of at most
`4096 * 64 = 262144` bytes.  The panel displays the last complete frame until
the next one arrives.  When the JPEG length is an exact multiple of 512, MSI's
driver appends one `0x00` byte so the transfer never needs a zero-length
packet.

Frames must be **baseline JPEG with 4:2:0 chroma subsampling** at 480×480.
The panel's decoder accepts 4:4:4 frames without reporting an error but
renders them black.  This is what Pillow writes by default for `quality=90`.

### Session sequence

1. If the panel still shows its own animation, send `extendedDisplay` over
   HID (twice).  The handoff can reboot the panel's USB stack, so close the
   HID handle, wait for the device to re-enumerate and give it a moment to
   settle.
2. Open interface 0, read the device parameters and run the RSA handshake.
3. Send the frame(s).
4. To return the panel to its animation, send `reboot` over HID instead of
   disabling host display mode.

The bulk handle becomes stale when the panel re-enumerates; reopen interface 0
and re-authenticate before resending.

## Sources

The protocol was established from USB captures, MSI's `AicUsbDisplayDriver.dll`
and `UC_Coreliquid.dll`, and these community implementations:

- <https://github.com/PolybiusPro/MSI-P13-Control>
- <https://github.com/stel-b/p13-lightweight-aio-display>
- <https://github.com/Schorakbi/aio-screen>
- <https://github.com/hevnsnt/artinchip-linux>
