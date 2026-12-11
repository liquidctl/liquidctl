# MSI MPG Coreliquid P13
_Driver API and source code available in [`liquidctl.driver.msi_p13`](../liquidctl/driver/msi_p13.py)._

_New in git._<br>

The MPG Coreliquid P13 is a 480×480 LCD AIO whose panel is an ArtInChip USB
display. The pump and the fans are wired to the motherboard headers, so this
driver only controls the screen; fan and pump speeds cannot be set through
liquidctl on this model.

The cooler exposes two USB interfaces: a HID control channel (`33c3:0e02`,
interface 1) used for the status and for the screen settings, and the bulk
display channel (interface 0) that carries the images.

## Initialization

Initialization reads the status and claims the panel for host content. After a
cold boot the panel loops its own animation until it is claimed, so run
`initialize` (or any other command that draws on the screen) before sending
images.

```
# liquidctl initialize
MSI MPG Coreliquid P13
├── Model                       MPG CORELIQUID P13 Series
├── Manufacturer                                      MSI
├── Serial number                    BYZL2538WC07AM003144
├── Firmware OS                                      RTOS
├── Application version                           V1.0.11
├── Firmware version                      P13_20251204v01
├── SDK version                                    V1.2.0
├── Hardware version                                 V2.0
├── Brightness                                        100  %
├── Rotation                                            0  °
├── Host display                                  enabled
├── Realtime display                             disabled
├── Boot finished                                       1
├── Display protocol version                            5
├── Display resolution                            480x480
├── Display frame rate                                 60  fps
└── Display authentication                  authenticated
```

Claiming the panel can make its USB stack re-enumerate; the driver reopens the
display channel automatically when that happens.

## Monitoring

```
# liquidctl status
MSI MPG Coreliquid P13
├── Model                       MPG CORELIQUID P13 Series
├── Manufacturer                                      MSI
├── Serial number                    BYZL2538WC07AM003144
├── Firmware OS                                      RTOS
├── Application version                           V1.0.11
├── Firmware version                      P13_20251204v01
├── SDK version                                    V1.2.0
├── Hardware version                                 V2.0
├── Brightness                                        100  %
├── Rotation                                            0  °
├── Host display                                  enabled
├── Realtime display                             disabled
└── Boot finished                                       1
```

## Screen

The screen accepts static images in any format supported by Pillow; images are
cropped to the panel aspect ratio and sent as JPEG. The panel only decodes
baseline 4:2:0 JPEG, which is what Pillow writes by default; the driver also
sends each still a few times so the panel latches it.

```
# liquidctl set lcd screen static image.png
```

`on` claims the panel for host content. `off` hands it back to the cooler's own
animation by rebooting the controller; the panel re-enumerates on the USB bus
and takes about ten seconds to come back.

```
# liquidctl set lcd screen on
# liquidctl set lcd screen off
```

Brightness can be set between 5 % and 100 %. Lower values are raised to 5 %:
below that the panel switches its backlight off completely, which cannot be
undone from the host.

```
# liquidctl set lcd screen brightness 60
```

Rotation can be set to `0`, `90`, `180` or `270`. `0` is upright, and the
firmware rotates the image by itself, so the host never rotates it.

```
# liquidctl set lcd screen orientation 90
```

## Notes

- Stop MSI Center (and its EZ Display module) before using the screen with
  liquidctl, otherwise both programs will fight over the display mode.
- `set lcd screen off` reboots the controller. The driver never disables host
  display mode directly and never uses the vendor requests that power the panel
  off: both operations have been observed to leave the firmware unresponsive
  until the cooler is fully powered down.
