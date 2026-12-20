# v4lpicker

A small **GTK4** viewer for V4L2 video-capture devices — built for a
*physical-console-over-USB* setup, where the HDMI outputs of several servers are
wired into one machine through USB capture adapters.

It replaces manually launched VLC (which behaves poorly under Wayland) with a
native GTK4/Wayland application: pick an input from a menu, watch it, switch
between inputs.

## Why it fits this machine

- **Only one capture device is active at a time.** When you switch inputs, the
  current GStreamer pipeline is fully torn down — releasing the V4L2/USB device —
  before the next one is opened. This respects the USB limitation that several
  capture adapters cannot stream simultaneously. A short retry handles the brief
  "device busy" window while a card is being released.
- **Metadata-only nodes are filtered out.** Each capture card exports two
  `/dev/videoN` nodes (one real video capture, one metadata-only). v4lpicker
  inspects the per-device `device_caps` from `VIDIOC_QUERYCAP` and lists only the
  real capture nodes.
- **Native GTK4/Wayland**, so it behaves well where VLC does not.

## Requirements

Everything needed is already part of a standard GNOME/GStreamer stack — **no
extra packages**:

- Python 3 + PyGObject (GTK4, GLib, Gdk)
- GStreamer (`v4l2src`, `decodebin`, `videoconvert`, `appsink`)
- pycairo

The user must be in the `video` group (to read `/dev/video*`).

## Usage

```sh
./v4lpicker.py                 # open the viewer; restores the last input
./v4lpicker.py --list          # list capture devices and exit
./v4lpicker.py --device /dev/video2
./v4lpicker.py --fullscreen
```

### In the window

- **Inputs ▾** (top-left): menu of capture devices — card name, `/dev/videoN`,
  and the USB port. The current one is bold.
- **Number keys `1`–`9`**: select that device directly.
- **`F11`** or **double-click**: toggle fullscreen. **`Esc`** leaves fullscreen.
- **`r`**: rescan devices.
- Toolbar buttons: fullscreen, screenshot (saves a PNG to
  `~/Pictures/v4lpicker/`), rescan, **rename** (pencil icon — gives the
  selected input a name such as `cocoa`; the name then appears in the menu,
  the status line and `--list`).
- The status line shows the active device, its resolution and framerate, or an
  error / "no video signal".

The last-selected input is remembered (keyed by USB port, which is stable across
reboots) in `~/.config/v4lpicker/config.json` and reopened on the next start.

## Names: what they are keyed on

Custom names live in `~/.config/v4lpicker/config.json` under `labels`:

```json
{"last_bus": "usb-0000:03:00.0-2.3.1", "last_path": "/dev/video0",
 "labels": [{"byid": "usb-MACROSILICON_USB3._0_capture",
             "bus": "usb-0000:03:00.0-2.3.1", "name": "cocoa"}]}
```

Two keys, in priority order:

1. **`byid` — the `/dev/v4l/by-id` product identifier.** Independent of the
   physical port, so a name *follows its adapter* when you move the USB cable
   to a different port.
2. **`bus` — the physical USB port.** Used when the by-id identifier is not
   unique: these capture cards have no USB serial, so the by-id name is just
   manufacturer+product, and two identical adapters would collide. For them the
   port is the only stable anchor (an entry with `byid: null`).

A name is dropped when you rename it to the empty string.

## How it works

```
v4l2src → queue → decodebin → videoconvert → capsfilter(BGRA) → appsink
                                                        │
                                              BUFFER probe (per frame)
                                                        │
                                    cairo ARGB32 surface  ← published atomically
                                                        │
                                        GTK4 DrawingArea (aspect-fit, bilinear)
```

- Frames are grabbed with a GStreamer **buffer probe** on the appsink pad (the
  GI binding here does not expose appsink's pull methods).
- The probe (GStreamer streaming thread) builds a `cairo.ImageSurface` and
  publishes it atomically; the GUI thread draws it — no locking, no tearing.
- `videoconvert` outputs packed BGRA, which matches cairo's ARGB32 byte order on
  little-endian, so colours are correct without conversion.

## Notes / limits

- Only video is shown; capture-card **audio** (a separate ALSA device, if any) is
  not handled.
- The capture format is whatever the card negotiates (typically MJPG 1080p);
  there is no per-device format/resolution picker yet.
- If a device disappears, an error is shown; press **r** / the rescan button to
  refresh the list.

## Install

```sh
make install        # as root: /usr/local, as a normal user: ~/.local
make uninstall
```

`make install` puts the viewer in `$(PREFIX)/bin/v4lpicker` (the `.py` suffix
is dropped) and the desktop entry in `$(PREFIX)/share/applications/`, with the
`Exec=` line rewritten to the installed location. The default prefix follows
the installing user — `/usr/local` for root, `~/.local` otherwise — and can be
overridden (`make install PREFIX=/opt/v4lpicker`) or staged (`DESTDIR=...`).

After a normal-user install, make sure `~/.local/bin` is in your `PATH`.
