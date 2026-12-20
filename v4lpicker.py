#!/usr/bin/env python3
"""
v4lpicker — a GTK4 viewer for V4L2 video capture devices (USB HDMI capture cards).

Built for a "physical console over USB" setup: the HDMI outputs of several
servers are wired into this machine through USB capture adapters, and this app
lets you switch between those captures from a menu and view them — as a native
GTK4/Wayland application (VLC behaves poorly under Wayland).

Only one capture device is active at a time. When you switch inputs, the current
GStreamer pipeline is fully torn down (releasing the V4L2/USB device) before the
next one is opened. That respects the common USB limitation that several capture
adapters cannot stream at the same time.

Dependencies — all part of a standard GNOME/GStreamer stack, nothing extra:
    GTK4 + PyGObject, GStreamer (v4l2src, decodebin, videoconvert, appsink),
    pycairo.

Usage:
    v4lpicker                 # open the viewer, restore the last input
    v4lpicker --list          # list capture devices and exit
    v4lpicker --device /dev/video2
    v4lpicker --fullscreen
"""

from __future__ import annotations

import argparse
import fcntl
import glob
import json
import os
import re
import struct
import sys
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gst", "1.0")
from gi.repository import Gtk, Gio, GLib, Gdk, Gst  # noqa: E402
import cairo  # noqa: E402

APP_ID = "org.v4lpicker.Viewer"
CONFIG_DIR = os.path.join(GLib.get_user_config_dir(), "v4lpicker")
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")

# Milliseconds to wait after tearing down one pipeline before opening the next,
# so the USB/V4L2 device is fully released (only one adapter at a time).
SWITCH_DELAY_MS = 250


# --------------------------------------------------------------------------- #
#  V4L2 device discovery (raw ioctl — no external tools required)
# --------------------------------------------------------------------------- #

VIDIOC_QUERYCAP = 0x80685600
V4L2_CAP_VIDEO_CAPTURE = 0x00000001
_CAP_SIZE = struct.calcsize("=16s32s32sIII3I")  # sizeof(struct v4l2_capability) == 104


def _query_cap(path: str):
    """Return info dict if *path* is a video *capture* node, else None.

    We inspect the per-device ``device_caps`` field (not the global ``caps``),
    because a capture card often exports a second, metadata-only node whose
    global caps still claim VIDEO_CAPTURE.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        buf = bytearray(_CAP_SIZE)
        fcntl.ioctl(fd, VIDIOC_QUERYCAP, buf, True)
        driver, card, bus, _ver, _caps, devcaps = struct.unpack_from("=16s32s32sIII", buf, 0)
        if not devcaps & V4L2_CAP_VIDEO_CAPTURE:
            return None
        def _s(b):
            return b.rstrip(b"\0").decode("utf-8", "replace").strip()
        return {"path": path, "card": _s(card) or os.path.basename(path),
                "bus": _s(bus), "driver": _s(driver)}
    except OSError:
        return None
    finally:
        os.close(fd)


def _vid_index(path: str) -> int:
    try:
        return int(os.path.basename(path).removeprefix("video"))
    except ValueError:
        return 0


def scan_devices(reuse: dict | None = None) -> list[dict]:
    """Enumerate V4L2 video-capture devices.

    *reuse* maps a device path to cached info that should be used as-is instead
    of re-opened — we use this for the device we are actively streaming from, so
    a rescan never touches a busy node.
    """
    reuse = reuse or {}
    out = []
    for path in sorted(glob.glob("/dev/video*"), key=_vid_index):
        if path in reuse:
            out.append(reuse[path])
            continue
        info = _query_cap(path)
        if info:
            out.append(info)
    return out


def device_label(dev: dict, name: str | None = None) -> str:
    """Compact, human-friendly label: name/card · node · usb port."""
    port = dev.get("bus", "").rsplit("-", 1)[-1] if "-" in dev.get("bus", "") else ""
    parts = [name or dev["card"], dev["path"]]
    if port:
        parts.append("port " + port)
    return "  ·  ".join(parts)


def scan_idents(capture_paths: set) -> dict:
    """Map capture device path -> /dev/v4l/by-id product identifier.

    Only identifiers belonging to exactly one of *capture_paths* are returned:
    cheap capture cards often have no USB serial, in which case the by-id name
    is just manufacturer+product and two identical adapters would collide.
    A colliding identifier is useless as a stable key, so it is dropped here
    and callers fall back to the physical USB port.
    """
    found = {}
    for link in glob.glob("/dev/v4l/by-id/*"):
        path = os.path.realpath(link)
        if path not in capture_paths:
            continue  # skip metadata nodes and dangling links
        m = re.match(r"^(.*)-video-index\d+$", os.path.basename(link))
        if m:
            found[path] = m.group(1)
    counts = {}
    for ident in found.values():
        counts[ident] = counts.get(ident, 0) + 1
    return {p: i for p, i in found.items() if counts[i] == 1}


def find_label(labels: list, dev: dict, ident: str | None) -> str | None:
    """Name for *dev*, or None.

    1. by unique by-id identifier — the name follows the adapter even if the
       USB cable is moved to a different port;
    2. by physical USB port — the only stable anchor for identical adapters
       (no serials). A port entry whose by-id differs from the device's is
       NOT matched: after a swap that port belongs to a different adapter.
    """
    if ident:
        for e in labels:
            if e.get("byid") == ident:
                return e.get("name") or None
    for e in labels:
        if e.get("bus") == dev.get("bus") and e.get("byid") in (None, ident):
            return e.get("name") or None
    return None


def read_config() -> dict:
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            cfg = json.load(f)
        return cfg if isinstance(cfg, dict) else {}
    except (OSError, ValueError):
        return {}


# --------------------------------------------------------------------------- #
#  One capture pipeline for one V4L2 device
# --------------------------------------------------------------------------- #

class CaptureSession:
    """Owns a GStreamer pipeline that captures a single V4L2 device.

    Frames are delivered (on the GStreamer streaming thread) as fully-rendered
    ``cairo.ImageSurface`` objects via *on_frame*. The surface is created and
    filled here, then published atomically, so the GUI thread can draw it without
    any locking or tearing.
    """

    MAX_ATTEMPTS = 3

    def __init__(self, device: dict, on_frame, on_status, on_error):
        self.device = device
        self.on_frame = on_frame
        self.on_status = on_status
        self.on_error = on_error

        self.pipeline = None
        self._conv = None
        self._cf = None
        self._bus = None

        self._stopped = False
        self._attempts = 0
        self._frames = 0
        self._dims = None
        self._start_time = 0.0
        self._last_total = 0
        self._last_tick = 0.0
        self._timers: list[int] = []

    # -- public lifecycle -------------------------------------------------- #

    def start(self):
        self._stopped = False
        self._start_time = self._last_tick = time.monotonic()
        self._last_total = 0
        self._build()
        self.pipeline.set_state(Gst.State.PLAYING)
        self._timers.append(GLib.timeout_add(1000, self._tick))

    def stop(self):
        self._stopped = True
        for t in self._timers:
            GLib.source_remove(t)
        self._timers.clear()
        self._teardown()

    # -- internals --------------------------------------------------------- #

    def _teardown(self):
        if self.pipeline is not None:
            try:
                self.pipeline.set_state(Gst.State.NULL)
            except Exception:
                pass
        self.pipeline = None
        self._bus = None
        self._conv = None
        self._cf = None

    def _build(self):
        p = Gst.Pipeline.new()
        self.pipeline = p

        src = Gst.ElementFactory.make("v4l2src", "src")
        src.set_property("device", self.device["path"])

        queue = Gst.ElementFactory.make("queue", "q")
        queue.set_property("max-size-buffers", 4)
        try:
            queue.set_property("leaky", 2)  # downstream: keep newest frames
        except Exception:
            pass

        dec = Gst.ElementFactory.make("decodebin", "dec")
        self._conv = Gst.ElementFactory.make("videoconvert", "conv")
        self._cf = Gst.ElementFactory.make("capsfilter", "cf")
        self._cf.set_property("caps", Gst.Caps.from_string("video/x-raw,format=BGRA"))

        sink = Gst.ElementFactory.make("appsink", "sink")
        sink.set_property("max-buffers", 1)
        sink.set_property("drop", True)
        sink.set_property("sync", False)

        for e in (src, queue, dec, self._conv, self._cf, sink):
            p.add(e)
        src.link(queue)
        queue.link(dec)
        self._conv.link(self._cf)
        self._cf.link(sink)

        dec.connect("pad-added", self._on_pad_added)

        # Grab frames with a buffer probe on the appsink sink pad (the GI
        # binding here does not expose appsink's pull methods).
        spad = sink.get_static_pad("sink")
        spad.add_probe(Gst.PadProbeType.BUFFER, self._on_probe, None)

        bus = p.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self._on_bus_message)
        self._bus = bus

    def _on_pad_added(self, _dec, pad):
        if pad.get_direction() == Gst.PadDirection.SRC and self._conv is not None:
            pad.link(self._conv.get_static_pad("sink"))

    def _query_dims(self):
        try:
            caps = self._cf.get_static_pad("src").get_current_caps()
            st = caps.get_structure(0)
            return st.get_int("width")[1], st.get_int("height")[1]
        except Exception:
            return None

    def _on_probe(self, _pad, pinfo, _ud):
        if self._stopped:
            return Gst.PadProbeReturn.OK
        buf = pinfo.get_buffer()
        ok, mi = buf.map(Gst.MapFlags.READ)
        if not ok:
            return Gst.PadProbeReturn.OK
        try:
            self._frames += 1
            if self._dims is None:
                self._dims = self._query_dims()
            dims = self._dims
            if not dims:
                return Gst.PadProbeReturn.OK
            w, h = dims
            if mi.size < w * h * 4:
                return Gst.PadProbeReturn.OK  # unexpected short buffer; skip

            # videoconvert emits packed BGRA (stride == w*4). Build an ARGB32
            # surface (same byte order on little-endian) and copy row by row so
            # any cairo stride padding is handled.
            surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
            cs = surf.get_stride()
            surf.flush()
            data = surf.get_data()
            sd = mi.data
            stride = w * 4
            for row in range(h):
                data[row * cs:row * cs + w * 4] = sd[row * stride:row * stride + w * 4]
            # Direct writes bypass Cairo; otherwise it can treat the surface as clear.
            surf.mark_dirty()
            self.on_frame(surf)
        finally:
            buf.unmap(mi)
        return Gst.PadProbeReturn.OK

    def _on_bus_message(self, _bus, msg):
        if msg.type == Gst.MessageType.ERROR:
            err, debug = msg.parse_error()
            text = err.message or "capture error"
            if debug:
                text += f": {debug}"
            # A device that is still being released by the previous pipeline can
            # momentarily report "busy"; retry a couple of times before giving up.
            if (not self._stopped) and self._frames == 0 and self._attempts < self.MAX_ATTEMPTS:
                self._attempts += 1
                self._restart()
                return
            self.on_error(text)
        elif msg.type == Gst.MessageType.WARNING:
            pass  # ignore benign warnings

    def _restart(self):
        for t in self._timers:
            GLib.source_remove(t)
        self._timers.clear()
        self._teardown()
        if not self._stopped:
            GLib.timeout_add(400, self._retry_start)

    def _retry_start(self):
        # Only restart if we were not permanently stopped in the meantime
        # (e.g. the user switched to another device during the retry delay).
        if self._stopped:
            return False
        self.start()
        return False

    def _tick(self):
        if self._stopped:
            return False
        now = time.monotonic()
        if self._frames == 0:
            # No frames at all: after a grace period, report "no signal".
            if now - self._start_time >= 6:
                self.on_status(f"{device_label(self.device)}  ·  no video signal", False)
            return True
        dt = now - self._last_tick
        self._last_tick = now
        if dt > 0:
            fps = (self._frames - self._last_total) / dt
            self._last_total = self._frames
            if self._dims and fps > 0:
                w, h = self._dims
                self.on_status(
                    f"{device_label(self.device)}  ·  {w}×{h}  ·  {fps:4.1f} fps", False)
        return True  # repeat


# --------------------------------------------------------------------------- #
#  Main window
# --------------------------------------------------------------------------- #

class ViewerWindow(Gtk.ApplicationWindow):
    def __init__(self, app: Gtk.Application, initial_device=None, fullscreen=False):
        super().__init__(application=app)
        self.set_default_size(1000, 620)

        self._latest = None            # latest published cairo surface
        self._frame_seq = 0            # bumped by the streaming thread per frame
        self._last_seq = -1            # last sequence the redraw timer drew
        self._session: CaptureSession | None = None
        self._active_dev: dict | None = None
        self._devices: list[dict] = []
        self._pending_timer = None
        self._is_fullscreen = False
        self._want_fullscreen = fullscreen

        self._cfg = read_config()
        self._labels: list[dict] = self._cfg.get("labels", [])
        self._idents: dict[str, str] = {}   # capture path -> unique by-id
        self._raw_status = ("", False)      # undecorated status, for relabel

        self._build_ui()
        self._load_css()

        self.connect("close-request", self._on_close_request)

        # Schedule redraws on the GTK thread when a new frame lands.
        self._redraw_timer = GLib.timeout_add(16, self._redraw_tick)

        self.rescan()
        dev = initial_device
        if dev is None:
            dev = self._restore_last()
        if dev is not None:
            self.select_device(dev)
        else:
            self._set_status("Select an input from the “Inputs” menu.", False)

    # -- UI construction --------------------------------------------------- #

    def _build_ui(self):
        header = Gtk.HeaderBar()
        header.set_show_title_buttons(True)
        self.set_titlebar(header)

        self.menu_btn = Gtk.MenuButton()
        self.menu_btn.set_label("Inputs ▾")
        self.menu_btn.set_tooltip_text("Select a capture input")
        header.pack_start(self.menu_btn)

        for icon, tip, cb in (
            ("view-fullscreen-symbolic", "Toggle fullscreen (F11)", lambda *_: self.toggle_fullscreen()),
            ("camera-photo-symbolic", "Save a screenshot of the current frame", lambda *_: self.screenshot()),
            ("view-refresh-symbolic", "Rescan capture devices", lambda *_: self.rescan()),
            ("document-edit-symbolic", "Rename the selected input", lambda *_: self.rename_dialog()),
        ):
            b = Gtk.Button.new_from_icon_name(icon)
            b.set_tooltip_text(tip)
            b.connect("clicked", cb)
            header.pack_end(b)

        # Device menu (a popover with one button per device — robust, no action
        # resolution needed).
        self.menu_popover = Gtk.Popover()
        self.menu_popover.set_autohide(True)
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_propagate_natural_height(True)
        self.menu_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        for m in ("margin_top", "margin_bottom", "margin_start", "margin_end"):
            getattr(self.menu_box, f"set_{m}")(6)
        scroller.set_child(self.menu_box)
        self.menu_popover.set_child(scroller)
        self.menu_btn.set_popover(self.menu_popover)

        # Video surface
        self.video = Gtk.DrawingArea()
        self.video.set_hexpand(True)
        self.video.set_vexpand(True)
        self.video.set_draw_func(self._on_draw, None)
        self.video.add_css_class("video")

        click = Gtk.GestureClick.new()
        click.connect("pressed", self._on_click)
        self.video.add_controller(click)

        # Status bar
        self.status = Gtk.Label()
        self.status.set_xalign(0)
        self.status.set_margin_start(10)
        self.status.set_margin_end(10)
        self.status.set_margin_top(3)
        self.status.set_margin_bottom(3)
        self.status.set_ellipsize(3)  # PANGO_ELLIPSIZE_END
        self.status.add_css_class("status")

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        root.append(self.video)
        root.append(self.status)
        self.set_child(root)

        key = Gtk.EventControllerKey.new()
        key.connect("key-pressed", self._on_key)
        self.add_controller(key)

    def _load_css(self):
        css = b"""
        .video { background-color: black; }
        .status { color: #b8b8b8; }
        .status-error { color: #ff7a7a; }
        .device-current { font-weight: bold; }
        """
        provider = Gtk.CssProvider()
        provider.load_from_data(css)
        try:
            prio = Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        except AttributeError:
            prio = Gtk.StyleProviderPriority.APPLICATION
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), provider, prio)

    # -- device menu / selection ------------------------------------------ #

    def rescan(self):
        reuse = {}
        if self._session is not None and self._active_dev:
            reuse[self._active_dev["path"]] = self._active_dev
        self._devices = scan_devices(reuse)
        self._idents = scan_idents({d["path"] for d in self._devices})
        self._rebuild_menu()

    def _rebuild_menu(self):
        child = self.menu_box.get_first_child()
        while child:
            nxt = child.get_next_sibling()
            self.menu_box.remove(child)
            child = nxt

        if not self._devices:
            lbl = Gtk.Label(label="No capture devices found.")
            lbl.set_margin_top(8)
            lbl.set_margin_bottom(8)
            self.menu_box.append(lbl)
        else:
            for dev in self._devices:
                btn = Gtk.Button(label=device_label(dev, self._label_for(dev)))
                btn.set_hexpand(True)
                btn.set_tooltip_text(f"{dev['card']} — {dev['path']} — {dev.get('bus', '')}")
                if self._active_dev and dev["path"] == self._active_dev["path"]:
                    btn.add_css_class("device-current")
                btn.connect("clicked", self._on_menu_device, dev)
                self.menu_box.append(btn)

        rbtn = Gtk.Button(label="⟳  Refresh")
        rbtn.connect("clicked", lambda *_: (self.rescan(), self.menu_popover.popdown()))
        self.menu_box.append(rbtn)

    def _on_menu_device(self, _btn, dev):
        self.menu_popover.popdown()
        self.select_device(dev)

    def select_device(self, dev: dict):
        if self._session is not None and self._active_dev and dev["path"] == self._active_dev["path"]:
            return  # already showing it

        if self._pending_timer:
            GLib.source_remove(self._pending_timer)
            self._pending_timer = None
        if self._session is not None:
            self._session.stop()
            self._session = None

        self._active_dev = dev
        self._latest = None
        self.video.queue_draw()
        self._rebuild_menu()
        self._set_status(f"Connecting to {device_label(dev, self._label_for(dev))} …", False)

        def go():
            self._pending_timer = None
            self._session = CaptureSession(
                dev, on_frame=self._on_frame,
                on_status=self._on_session_status, on_error=self._on_session_error)
            self._session.start()
            self._save_last(dev)

        # Give the previously opened device a moment to be fully released.
        self._pending_timer = GLib.timeout_add(SWITCH_DELAY_MS, go)

    # -- frame / status handling ------------------------------------------- #

    def _on_frame(self, surf):
        # Called on the GStreamer streaming thread: publish the frame and bump a
        # sequence number. No GTK calls here — the main-thread _redraw_tick timer
        # notices the new sequence and calls queue_draw.
        self._latest = surf
        self._frame_seq += 1

    def _redraw_tick(self):
        seq = self._frame_seq
        if seq != self._last_seq:
            self._last_seq = seq
            self.video.queue_draw()
        return True

    def _on_session_status(self, text, is_error):
        # The session reports statuses built from the plain device label; swap
        # in the custom name when this device has one, so renames show up here
        # without the capture session knowing about labels at all.
        self._raw_status = (text, is_error)   # keep the undecorated text
        dev = self._active_dev
        if dev is not None:
            name = self._label_for(dev)
            if name:
                plain = device_label(dev)
                if text.startswith(plain):
                    text = device_label(dev, name) + text[len(plain):]
        self._set_status(text, is_error)

    def _on_session_error(self, text):
        self._on_session_status(text, True)

    def _set_status(self, text, is_error):
        self.status.set_text(text)
        if is_error:
            self.status.add_css_class("status-error")
        else:
            self.status.remove_css_class("status-error")

    # -- drawing ------------------------------------------------------------ #

    def _on_draw(self, area, cr, width, height, _ud):
        cr.set_source_rgb(0, 0, 0)
        cr.paint()
        surf = self._latest
        if surf is None:
            self._draw_placeholder(cr, width, height)
            return
        w, h = surf.get_width(), surf.get_height()
        if w <= 0 or h <= 0:
            return
        scale = min(width / w, height / h)
        dw, dh = w * scale, h * scale
        dx, dy = (width - dw) / 2, (height - dh) / 2
        cr.save()
        cr.translate(dx, dy)
        cr.scale(scale, scale)
        pattern = cairo.SurfacePattern(surf)
        pattern.set_filter(cairo.FILTER_BILINEAR)
        cr.set_source(pattern)
        cr.rectangle(0, 0, w, h)
        cr.fill()
        cr.restore()

    def _draw_placeholder(self, cr, width, height):
        text = "Waiting for video…" if self._active_dev else "No input selected"
        cr.set_source_rgb(0.55, 0.55, 0.55)
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(20)
        ext = cr.text_extents(text)
        cr.move_to((width - ext.width) / 2 - ext.x_bearing,
                   (height - ext.height) / 2 - ext.y_bearing)
        cr.show_text(text)

    # -- input -------------------------------------------------------------- #

    def _on_key(self, _ctrl, keyval, _keycode, _state):
        if keyval == Gdk.KEY_F11:
            self.toggle_fullscreen()
            return True
        if keyval == Gdk.KEY_Escape and self._is_fullscreen:
            self.toggle_fullscreen()
            return True
        if Gdk.KEY_1 <= keyval <= Gdk.KEY_9:
            idx = keyval - Gdk.KEY_1
            if idx < len(self._devices):
                self.select_device(self._devices[idx])
                return True
        if keyval == Gdk.KEY_r:
            self.rescan()
            return True
        return False

    def _on_click(self, _gesture, n_press, _x, _y):
        if n_press == 2:
            self.toggle_fullscreen()

    def toggle_fullscreen(self):
        if self._is_fullscreen:
            self.unfullscreen()
            self._is_fullscreen = False
        else:
            self.fullscreen()
            self._is_fullscreen = True

    def screenshot(self):
        surf = self._latest
        if surf is None:
            self._set_status("⚠  Nothing to capture yet.", True)
            return
        pictures = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_PICTURES) \
            or os.path.expanduser("~/Pictures")
        out_dir = os.path.join(pictures, "v4lpicker")
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, time.strftime("v4lpicker-%Y%m%d-%H%M%S.png"))
        surf.write_to_png(path)
        self._set_status(f"Saved screenshot: {path}", False)

    # -- labels (rename) --------------------------------------------------- #

    def _label_for(self, dev):
        return find_label(self._labels, dev, self._idents.get(dev["path"]))

    def _entry_matches(self, e, dev, ident):
        """True if label entry *e* is the one that currently names *dev*."""
        if ident and e.get("byid") == ident:
            return True
        return (e.get("bus") == dev.get("bus")
                and e.get("byid") in (None, ident))

    def rename_dialog(self):
        dev = self._active_dev
        if dev is None:
            self._set_status("⚠  Select an input before renaming it.", True)
            return

        dlg = Gtk.Dialog(transient_for=self, modal=True,
                         title=f"Rename  {dev['path']}")
        dlg.add_button("Cancel", Gtk.ResponseType.CANCEL)
        ok = dlg.add_button("Rename", Gtk.ResponseType.OK)
        dlg.set_default_response(Gtk.ResponseType.OK)

        box = dlg.get_content_area()
        box.set_spacing(8)
        for m in ("margin_top", "margin_bottom", "margin_start", "margin_end"):
            getattr(box, f"set_{m}")(12)
        entry = Gtk.Entry()
        entry.set_text(self._label_for(dev) or "")
        entry.set_placeholder_text("e.g.  cocoa")
        entry.set_activates_default(True)
        entry.set_width_chars(28)
        box.append(entry)
        hint = Gtk.Label(label="The name follows the adapter itself (via "
                               "/dev/v4l/by-id) when that identifier is unique; "
                               "otherwise it is tied to the USB port.")
        hint.set_wrap(True)
        hint.set_xalign(0)
        hint.add_css_class("dim-label")
        box.append(hint)

        entry.connect("activate", lambda *_: ok.clicked())

        def _resp(_dlg, rid):
            if rid == Gtk.ResponseType.OK:
                self._set_label(dev, entry.get_text().strip())
            dlg.destroy()

        dlg.connect("response", _resp)
        dlg.present()

    def _set_label(self, dev, name):
        ident = self._idents.get(dev["path"])
        self._labels = [e for e in self._labels
                        if not self._entry_matches(e, dev, ident)]
        if name:
            self._labels.append({"byid": ident, "bus": dev.get("bus"),
                                 "name": name})
        self._cfg["labels"] = self._labels
        self._write_config()
        self._rebuild_menu()
        # Refresh whatever the status line currently shows, under the new name.
        if self._session is not None and self._raw_status[0]:
            self._on_session_status(*self._raw_status)

    # -- persistence -------------------------------------------------------- #

    def _write_config(self):
        try:
            os.makedirs(CONFIG_DIR, exist_ok=True)
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(self._cfg, f)
        except OSError:
            pass

    def _save_last(self, dev):
        self._cfg["last_bus"] = dev.get("bus")
        self._cfg["last_path"] = dev.get("path")
        self._write_config()

    def _restore_last(self):
        bus, path = self._cfg.get("last_bus"), self._cfg.get("last_path")
        for dev in self._devices:
            if bus and dev.get("bus") == bus:
                return dev
        for dev in self._devices:
            if path and dev.get("path") == path:
                return dev
        return None

    # -- cleanup ------------------------------------------------------------ #

    def _on_close_request(self, _win):
        app = self.get_application()
        if app is not None:
            app.quit()
        return False  # allow the window to close normally

    def cleanup(self):
        if self._redraw_timer:
            GLib.source_remove(self._redraw_timer)
            self._redraw_timer = None
        if self._pending_timer:
            GLib.source_remove(self._pending_timer)
            self._pending_timer = None
        if self._session is not None:
            self._session.stop()
            self._session = None


# --------------------------------------------------------------------------- #
#  Application
# --------------------------------------------------------------------------- #

class V4lPickerApp(Gtk.Application):
    def __init__(self, initial_device=None, fullscreen=False, quit_after=None):
        super().__init__(application_id=APP_ID)
        self.initial_device = initial_device
        self.fullscreen = fullscreen
        self.quit_after = quit_after
        self.window = None

    def do_startup(self):
        Gtk.Application.do_startup(self)
        Gst.init(None)

    def do_activate(self):
        if self.window is None:
            dev = self.initial_device
            if isinstance(dev, str):
                dev = next((d for d in scan_devices() if d["path"] == dev), None)
            self.window = ViewerWindow(self, initial_device=dev, fullscreen=self.fullscreen)
        self.window.present()
        if self.window._want_fullscreen and not self.window._is_fullscreen:
            self.window.toggle_fullscreen()
            self.window._want_fullscreen = False
        if self.quit_after:
            GLib.timeout_add(self.quit_after, lambda: (self.quit(), False)[1])

    def do_shutdown(self):
        if self.window is not None:
            self.window.cleanup()
        Gtk.Application.do_shutdown(self)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="v4lpicker",
        description="View and switch between V4L2 video capture devices (HDMI capture cards).")
    parser.add_argument("--list", action="store_true",
                        help="list capture devices and exit")
    parser.add_argument("--device", "-d", metavar="DEV",
                        help="device to open at startup, e.g. /dev/video2")
    parser.add_argument("--fullscreen", "-f", action="store_true",
                        help="start in fullscreen mode")
    parser.add_argument("--quit-after", metavar="MS", type=int, default=None,
                        help=argparse.SUPPRESS)  # used for automated smoke tests
    args = parser.parse_args(argv)

    if args.list:
        devs = scan_devices()
        if not devs:
            print("No V4L2 video capture devices found.")
            return 0
        idents = scan_idents({d["path"] for d in devs})
        labels = read_config().get("labels", [])
        for d in devs:
            name = find_label(labels, d, idents.get(d["path"]))
            suffix = f"\t{name}" if name else ""
            print(f"{d['path']}\t{d['card']}\t{d['bus']}{suffix}")
        return 0

    app = V4lPickerApp(initial_device=args.device, fullscreen=args.fullscreen,
                       quit_after=args.quit_after)
    return app.run([sys.argv[0]])


if __name__ == "__main__":
    sys.exit(main())
