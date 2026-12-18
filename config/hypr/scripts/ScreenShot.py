#!/usr/bin/env python3
"""Lightshot-style screenshot overlay (bound to Print in keybinds.lua).

Every monitor is frozen on the frame it showed when the key was pressed, under
an overlay-layer surface: above fullscreen windows and holding the keyboard, so
it behaves the same inside a game. Selecting, drawing, copying and saving all
happen on that one overlay; no second window opens.

  drag                    select an area (edges resize, drag inside moves)
  toolbar / P L A R M T   pen, line, arrow, rectangle, marker, text
  scroll                  stroke width / text size
  Shift while drawing     snap lines to 45°, rectangles to squares
  Ctrl+Z                  undo
  Enter / Ctrl+C          copy to clipboard and close
  Ctrl+S                  save to ~/Pictures/Screenshots and close
  Ctrl+Shift+S            save as…
  Ctrl+A                  select the whole monitor
  arrows                  nudge the selection (Shift: 10 px)
  Esc                     close

With no selection, copy/save take the whole monitor under the pointer.
A selection may span monitors. Where their scales differ the result takes the
larger one (the 1x part is enlarged to match eDP-2's 1.6x, as grim does), and
any part of it that no monitor covers stays transparent.

The mouse pointer is in the frame if it was visible at the key press:
cursor:no_hardware_cursors = 1 (system-settings.lua) makes Hyprland draw it
into the monitor image. Hiding it first (cursor:invisible) is not an option,
a capture taken 50 ms after that still had it.

Needs grim, wl-clipboard, gtk4-layer-shell, python-gobject and python-cairo.
"""
import fcntl
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

RUNTIME = os.environ.get("XDG_RUNTIME_DIR", "/tmp")


def start_capture():
    """Take the lock and start one grim per monitor.

    Returns (lock, tmpdir, {output: (path, process)}), or None when a
    screenshot overlay is already open. Uses nothing but the stdlib so it can
    run before the GTK imports below: the frame is grabbed ~15 ms after the
    key press instead of after GTK has started.
    """
    lock = open(os.path.join(RUNTIME, "screenshot.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return None
    tmp = tempfile.mkdtemp(prefix="screenshot-", dir=RUNTIME)
    monitors = json.loads(
        subprocess.run(["hyprctl", "monitors", "-j"], capture_output=True, check=True).stdout
    )
    jobs = {}
    for m in monitors:
        if m.get("disabled") or m.get("mirrorOf", "none") != "none":
            continue
        # One capture per output, each at its own pixel scale. PPM because
        # grim spends longer compressing a PNG than taking the shot.
        path = os.path.join(tmp, m["name"] + ".ppm")
        jobs[m["name"]] = (path, subprocess.Popen(["grim", "-t", "ppm", "-o", m["name"], path]))
    return lock, tmp, jobs


if __name__ == "__main__":
    CAPTURE = start_capture()
    if CAPTURE is None:
        sys.exit(0)

from ctypes import CDLL  # noqa: E402

CDLL("libgtk4-layer-shell.so")  # has to be loaded before libwayland-client
# GTK's default Vulkan renderer takes ~200 ms longer to put up the first frame.
os.environ["GSK_RENDERER"] = "gl"

import gi  # noqa: E402

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Gsk", "4.0")
gi.require_version("Graphene", "1.0")
gi.require_version("PangoCairo", "1.0")
gi.require_version("Gtk4LayerShell", "1.0")
gi.require_foreign("cairo")
import cairo  # noqa: E402
from gi.repository import Gdk, Gio, GLib, Graphene, Gtk, Pango, PangoCairo  # noqa: E402
from gi.repository import Gtk4LayerShell as LayerShell  # noqa: E402

NAMESPACE = "screenshot"  # layer namespace, matched by a layer_rule in window-rules.lua
SAVE_NAME = "Screenshot_%Y-%m-%d_%H-%M-%S.png"

# Toolbars: (id, tooltip, shortcut letter)
TOOLS = [
    ("pen", "Pen", "p"),
    ("line", "Line", "l"),
    ("arrow", "Arrow", "a"),
    ("rect", "Rectangle", "r"),
    ("marker", "Marker", "m"),
    ("text", "Text", "t"),
    ("color", "Colour", None),
    ("undo", "Undo  Ctrl+Z", None),
]
ACTIONS = [
    ("copy", "Copy  Ctrl+C", None),
    ("save", "Save  Ctrl+S", None),
    ("close", "Close  Esc", None),
]
TOOL_KEYS = {key: name for name, _, key in TOOLS if key}
TIPS = {name: f"{tip}  {key.upper()}" if key else tip for name, tip, key in TOOLS + ACTIONS}

PALETTE = [
    (1.00, 0.16, 0.16), (1.00, 0.58, 0.00), (1.00, 0.84, 0.04), (0.20, 0.78, 0.35), (0.20, 0.82, 0.88),
    (0.04, 0.52, 1.00), (0.75, 0.35, 0.95), (1.00, 0.40, 0.70), (1.00, 1.00, 1.00), (0.00, 0.00, 0.00),
]
PALETTE_COLS = 5

BTN, PAD, GAP = 28, 3, 6  # toolbar button size, padding, distance from the selection
SWATCH = 22
ICON = 16
MIN_WIDTH, MAX_WIDTH = 1, 12
EDGE_OUT, EDGE_IN = 6, 3  # how far outside / inside the border still grabs an edge

# X11 keycodes of the shortcut letters, for when the active layout is not
# Latin (us,bg here): Ctrl+C stays on the physical C key.
KEYCODES = {38: "a", 54: "c", 39: "s", 52: "z", 33: "p", 46: "l", 27: "r", 58: "m", 28: "t"}

RESIZE_CURSORS = {
    (-1, -1): "nw-resize", (0, -1): "n-resize", (1, -1): "ne-resize", (1, 0): "e-resize",
    (1, 1): "se-resize", (0, 1): "s-resize", (-1, 1): "sw-resize", (-1, 0): "w-resize",
}


def rgba(r, g, b, a=1.0):
    c = Gdk.RGBA()
    c.red, c.green, c.blue, c.alpha = r, g, b, a
    return c


DIM = rgba(0, 0, 0, 0.45)
WHITE = rgba(1, 1, 1)
EDGE_DARK = rgba(0, 0, 0, 0.55)
LABEL_BG = rgba(0.09, 0.09, 0.09, 0.88)
BAR_BG = (0.12, 0.12, 0.12, 0.95)
ICON_FG = (0.93, 0.93, 0.93)
ACTIVE_BG = (0.87, 0.87, 0.87)
ACTIVE_FG = (0.10, 0.10, 0.10)


def rect(x, y, w, h):
    return Graphene.Rect().init(x, y, w, h)


def clamp(v, lo, hi):
    return max(lo, min(v, hi))


def half_up(v):
    """Round to the nearest integer, halves upwards.

    round() sends halves to the even neighbour, so two edges a whole number
    of pixels apart could end up one pixel closer or further.
    """
    return math.floor(v + 0.5)


def notify(summary, body="", icon="camera-photo"):
    try:
        subprocess.Popen(["notify-send", "-a", "Screenshot", "-i", icon, summary, body])
    except OSError:
        pass


def load_ppm(path):
    """A grim PPM as a texture; the RGB bytes are used as they are."""
    with open(path, "rb") as f:
        data = f.read()
    m = re.match(rb"P6\s+(\d+)\s+(\d+)\s+255\s", data)
    w, h = int(m[1]), int(m[2])
    pixels = GLib.Bytes.new(data[m.end():])
    return Gdk.MemoryTexture.new(w, h, Gdk.MemoryFormat.R8G8B8, pixels, w * 3)


# ── Annotations ──────────────────────────────────────────────────────────────
# Coordinates are logical pixels in the compositor's global layout, so a
# drawing stays where it was made when the selection is moved or resized
# afterwards, and can run from one monitor onto the next.


class Ann:
    __slots__ = ("kind", "color", "width", "pts", "text")

    def __init__(self, kind, color, width, pts, text=""):
        self.kind, self.color, self.width, self.pts, self.text = kind, color, width, pts, text


def text_px(width):
    return 10 + width * 3


def marker_width(width):
    return width * 4 + 6


def text_layout(a, cr=None):
    if cr is None:
        layout = Pango.Layout.new(PangoCairo.FontMap.get_default().create_context())
    else:
        layout = PangoCairo.create_layout(cr)
    font = Pango.FontDescription.from_string("Sans Bold")
    font.set_absolute_size(text_px(a.width) * Pango.SCALE)
    layout.set_font_description(font)
    layout.set_text(a.text, -1)
    return layout


def ann_bbox(a):
    """(x0, y0, x1, y1) covering everything draw_ann() paints for `a`."""
    xs = [p[0] for p in a.pts]
    ys = [p[1] for p in a.pts]
    if a.kind == "text":
        w, h = text_layout(a).get_pixel_size()
        return xs[0] - 4, ys[0] - 4, xs[0] + w + 8, ys[0] + h + 4
    pad = {"marker": marker_width(a.width) / 2, "arrow": 8 + a.width * 3}.get(a.kind, a.width / 2) + 2
    return min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad


def draw_ann(cr, a, caret=False):
    cr.set_source_rgb(*a.color)
    cr.set_line_width(a.width)
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    cr.set_line_join(cairo.LINE_JOIN_ROUND)
    pts = a.pts
    if a.kind in ("pen", "marker"):
        if a.kind == "marker":
            # One stroke for the whole path, so it does not darken where it
            # crosses itself.
            cr.set_source_rgba(*a.color, 0.4)
            cr.set_line_width(marker_width(a.width))
        cr.move_to(*pts[0])
        # Curve through the midpoints: smoother than joining the samples.
        for (x1, y1), (x2, y2) in zip(pts[1:], pts[2:]):
            x0, y0 = cr.get_current_point()
            mx, my = (x1 + x2) / 2, (y1 + y2) / 2
            cr.curve_to(
                x0 + (x1 - x0) * 2 / 3, y0 + (y1 - y0) * 2 / 3,
                mx + (x1 - mx) * 2 / 3, my + (y1 - my) * 2 / 3,
                mx, my,
            )
        cr.line_to(*pts[-1])  # a single click still leaves a dot
        cr.stroke()
    elif a.kind == "line":
        cr.move_to(*pts[0])
        cr.line_to(*pts[1])
        cr.stroke()
    elif a.kind == "arrow":
        (x0, y0), (x1, y1) = pts
        length = math.hypot(x1 - x0, y1 - y0)
        if length < 1:
            return
        ux, uy = (x1 - x0) / length, (y1 - y0) / length
        head = min(length, 8 + a.width * 3)
        half = head * 0.42
        bx, by = x1 - ux * head, y1 - uy * head
        cr.set_line_cap(cairo.LINE_CAP_BUTT)
        cr.move_to(x0, y0)
        cr.line_to(bx + ux, by + uy)
        cr.stroke()
        cr.move_to(x1, y1)
        cr.line_to(bx - uy * half, by + ux * half)
        cr.line_to(bx + uy * half, by - ux * half)
        cr.close_path()
        cr.fill()
    elif a.kind == "rect":
        (x0, y0), (x1, y1) = pts
        cr.set_line_join(cairo.LINE_JOIN_MITER)
        cr.rectangle(min(x0, x1), min(y0, y1), abs(x1 - x0), abs(y1 - y0))
        cr.stroke()
    elif a.kind == "text":
        layout = text_layout(a, cr)
        cr.move_to(*pts[0])
        PangoCairo.show_layout(cr, layout)
        if caret:
            pos, _ = layout.get_cursor_pos(len(a.text.encode()))
            x = pts[0][0] + pos.x / Pango.SCALE + 1
            y = pts[0][1] + pos.y / Pango.SCALE
            cr.set_line_width(1.5)
            cr.move_to(x, y)
            cr.line_to(x, y + pos.height / Pango.SCALE)
            cr.stroke()


def snap_angle(p0, p1, square):
    """Shift held: constrain p1 to a square (rectangles) or to 45° steps (lines)."""
    dx, dy = p1[0] - p0[0], p1[1] - p0[1]
    if square:
        side = max(abs(dx), abs(dy))
        return p0[0] + math.copysign(side, dx), p0[1] + math.copysign(side, dy)
    angle = round(math.atan2(dy, dx) / (math.pi / 4)) * (math.pi / 4)
    length = math.hypot(dx, dy)
    return p0[0] + math.cos(angle) * length, p0[1] + math.sin(angle) * length


# ── Toolbar drawing ──────────────────────────────────────────────────────────


def draw_icon(cr, name, fg, color):
    """Draw toolbar icon `name` in the 16x16 box at the origin."""
    cr.set_source_rgb(*fg)
    cr.set_line_width(1.6)
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    cr.set_line_join(cairo.LINE_JOIN_ROUND)
    if name == "pen":
        cr.move_to(2, 12.5)
        cr.curve_to(5, 1, 9, 17, 14, 4)
    elif name == "line":
        cr.move_to(3, 13)
        cr.line_to(13, 3)
    elif name == "arrow":
        cr.move_to(3, 13)
        cr.line_to(12.5, 3.5)
        cr.move_to(6.5, 3)
        cr.line_to(13, 3)
        cr.line_to(13, 9.5)
    elif name == "rect":
        cr.set_line_join(cairo.LINE_JOIN_MITER)
        cr.rectangle(2.5, 3.5, 11, 9)
    elif name == "marker":
        cr.set_source_rgba(*fg, 0.55)
        cr.set_line_width(6)
        cr.set_line_cap(cairo.LINE_CAP_BUTT)
        cr.move_to(2, 11)
        cr.line_to(14, 5)
    elif name == "text":
        cr.move_to(3, 3.5)
        cr.line_to(13, 3.5)
        cr.move_to(8, 3.5)
        cr.line_to(8, 13)
    elif name == "color":
        cr.rectangle(2.5, 2.5, 11, 11)
        cr.set_source_rgb(*color)
        cr.fill_preserve()
        cr.set_source_rgba(*fg, 0.9)
        cr.set_line_width(1)
    elif name == "undo":
        cr.move_to(3, 6.5)
        cr.line_to(10, 6.5)
        cr.arc(10, 9.5, 3, -math.pi / 2, math.pi / 2)
        cr.line_to(6.5, 12.5)
        cr.move_to(6, 3.5)
        cr.line_to(3, 6.5)
        cr.line_to(6, 9.5)
    elif name == "copy":
        cr.rectangle(5.5, 5.5, 8, 8)
        cr.move_to(2.5, 10.5)
        cr.line_to(2.5, 2.5)
        cr.line_to(10.5, 2.5)
    elif name == "save":
        cr.move_to(8, 2.5)
        cr.line_to(8, 10)
        cr.move_to(4.5, 7)
        cr.line_to(8, 10.5)
        cr.line_to(11.5, 7)
        cr.move_to(2.5, 11)
        cr.line_to(2.5, 13.5)
        cr.line_to(13.5, 13.5)
        cr.line_to(13.5, 11)
    elif name == "close":
        cr.move_to(4, 4)
        cr.line_to(12, 12)
        cr.move_to(12, 4)
        cr.line_to(4, 12)
    cr.stroke()


def draw_bar(cr, bar, buttons, hover, tool, color):
    cr.set_source_rgba(*BAR_BG)
    cr.rectangle(*bar)
    cr.fill()
    for name, bx, by in buttons:
        active = name == tool
        if active or name == hover:
            cr.set_source_rgba(*(ACTIVE_BG if active else (1, 1, 1)), 1 if active else 0.14)
            cr.rectangle(bx, by, BTN, BTN)
            cr.fill()
        cr.save()
        cr.translate(bx + (BTN - ICON) / 2, by + (BTN - ICON) / 2)
        draw_icon(cr, name, ACTIVE_FG if active else ICON_FG, color)
        cr.restore()


def draw_palette(cr, box, swatches, current):
    cr.set_source_rgba(*BAR_BG)
    cr.rectangle(*box)
    cr.fill()
    for color, sx, sy in swatches:
        cr.rectangle(sx, sy, SWATCH, SWATCH)
        cr.set_source_rgb(*color)
        cr.fill()
        if color == current:
            cr.rectangle(sx - 1, sy - 1, SWATCH + 2, SWATCH + 2)
            cr.set_source_rgb(1, 1, 1)
            cr.set_line_width(2)
            cr.stroke()


# ── One overlay per monitor ──────────────────────────────────────────────────


class Canvas(Gtk.Widget):
    """The frozen frame of one monitor.

    The selection and the drawings belong to the App and use the compositor's
    global layout coordinates, so they can cross monitors; a canvas shows
    whatever part of them falls on its monitor, whose top-left is (ox, oy).
    """

    def __init__(self, app, texture, ox=0, oy=0):
        super().__init__()
        self.app = app
        self.tex = texture
        self.iw, self.ih = texture.get_width(), texture.get_height()
        self.ox, self.oy = ox, oy
        self.layer = None     # finished annotations on this monitor, as (texture, bounds)
        self.layer_stale = True

        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", self.on_press)
        drag.connect("drag-update", self.on_drag)
        drag.connect("drag-end", self.on_release)
        self.add_controller(drag)
        motion = Gtk.EventControllerMotion()
        motion.connect("enter", self.on_motion)
        motion.connect("motion", self.on_motion)
        motion.connect("leave", self.on_leave)
        self.add_controller(motion)
        scroll = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        scroll.connect("scroll", self.on_scroll)
        self.add_controller(scroll)
        self.set_cursor_from_name("crosshair")

    @property
    def scale(self):
        """Capture pixels per logical pixel (1.6 on eDP-2)."""
        return self.iw / max(1, self.get_width())

    def bounds(self):
        """This monitor in global coordinates: (x0, y0, x1, y1)."""
        return self.ox, self.oy, self.ox + self.get_width(), self.oy + self.get_height()

    def clip(self, x, y, w, h):
        """The part of a global rectangle on this monitor, as local (x0, y0, x1, y1), or None."""
        x0, y0 = max(x - self.ox, 0), max(y - self.oy, 0)
        x1, y1 = min(x + w - self.ox, self.get_width()), min(y + h - self.oy, self.get_height())
        return (x0, y0, x1, y1) if x1 > x0 and y1 > y0 else None

    # Pointer: hand everything to the App in global coordinates --------------

    def on_press(self, gesture, x, y):
        self.app.press(x + self.ox, y + self.oy)

    def on_drag(self, gesture, dx, dy):
        # Hyprland keeps sending a drag to the monitor it began on, with
        # coordinates past that monitor's edge once the pointer is on the next.
        _, sx, sy = gesture.get_start_point()
        shift = gesture.get_current_event_state() & Gdk.ModifierType.SHIFT_MASK
        self.app.drag_to(sx + dx + self.ox, sy + dy + self.oy, bool(shift))

    def on_release(self, gesture, dx, dy):
        self.app.release()

    def on_motion(self, controller, x, y):
        self.app.motion(self, x + self.ox, y + self.oy)

    def on_leave(self, controller):
        self.app.leave(self)

    def on_scroll(self, controller, dx, dy):
        self.app.scroll(dy)
        return True

    # Pixels -----------------------------------------------------------------

    def frame(self):
        """The capture as a cairo surface."""
        loader = Gdk.TextureDownloader.new(self.tex)
        loader.set_format(Gdk.MemoryFormat.B8G8R8A8_PREMULTIPLIED)
        data, stride = loader.download_bytes()
        return cairo.ImageSurface.create_for_data(
            bytearray(data.get_data()), cairo.FORMAT_ARGB32, self.iw, self.ih, stride
        )

    def build_layer(self):
        """Render the finished annotations once, into a texture.

        Redrawing them with cairo on every pointer motion would mean
        rasterising and uploading up to a full 2560x1600 surface per frame.
        """
        s = self.scale
        boxes = [ann_bbox(a) for a in self.app.anns]
        x0 = max(0, math.floor((min(b[0] for b in boxes) - self.ox) * s))
        y0 = max(0, math.floor((min(b[1] for b in boxes) - self.oy) * s))
        x1 = min(self.iw, math.ceil((max(b[2] for b in boxes) - self.ox) * s))
        y1 = min(self.ih, math.ceil((max(b[3] for b in boxes) - self.oy) * s))
        if x1 <= x0 or y1 <= y0:
            return None
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, x1 - x0, y1 - y0)
        cr = cairo.Context(surface)
        cr.translate(-x0, -y0)
        cr.scale(s, s)
        cr.translate(-self.ox, -self.oy)
        for a in self.app.anns:
            draw_ann(cr, a)
        surface.flush()
        texture = Gdk.MemoryTexture.new(
            x1 - x0, y1 - y0, Gdk.MemoryFormat.B8G8R8A8_PREMULTIPLIED,
            GLib.Bytes.new(bytes(surface.get_data())), surface.get_stride(),
        )
        return texture, (x0 / s, y0 / s, (x1 - x0) / s, (y1 - y0) / s)

    # Drawing ----------------------------------------------------------------

    def do_snapshot(self, snap):
        app = self.app
        W, H = self.get_width(), self.get_height()
        ox, oy = self.ox, self.oy
        snap.append_texture(self.tex, rect(0, 0, W, H))
        part = self.clip(*app.sel) if app.sel else None
        if part is None:
            snap.append_color(DIM, rect(0, 0, W, H))
        else:
            x0, y0, x1, y1 = part
            for r in ((0, 0, W, y0), (0, y1, W, H - y1), (0, y0, x0, y1 - y0), (x1, y0, W - x1, y1 - y0)):
                if r[2] > 0 and r[3] > 0:
                    snap.append_color(DIM, rect(*r))
            # Drawings, clipped to the selection.
            snap.push_clip(rect(x0, y0, x1 - x0, y1 - y0))
            if self.layer_stale:
                self.layer = self.build_layer() if app.anns else None
                self.layer_stale = False
            if self.layer:
                snap.append_texture(self.layer[0], rect(*self.layer[1]))
            live = app.cur or app.edit
            if live:
                bx0, by0, bx1, by1 = ann_bbox(live)
                bx0, by0, bx1, by1 = max(bx0 - ox, x0), max(by0 - oy, y0), min(bx1 - ox, x1), min(by1 - oy, y1)
                if bx1 > bx0 and by1 > by0:
                    cr = snap.append_cairo(rect(bx0, by0, bx1 - bx0, by1 - by0))
                    cr.translate(-ox, -oy)
                    draw_ann(cr, live, live is app.edit)
            snap.pop()
        if app.sel is None:
            return
        x, y, w, h = app.sel
        x, y = x - ox, y - oy

        # Border just outside the selected pixels, a whole number of device
        # pixels thick. Whatever lies on another monitor is drawn by that one.
        t = math.ceil(self.scale) / self.scale
        for r in ((x - t, y - t, w + 2 * t, t), (x - t, y + h, w + 2 * t, t), (x - t, y, t, h), (x + w, y, t, h)):
            snap.append_color(WHITE, rect(*r))

        selecting = app.drag and app.drag[0] == "select"
        if not selecting and w >= 24 and h >= 24:
            for hx in (x, x + w / 2, x + w):
                for hy in (y, y + h / 2, y + h):
                    if (hx, hy) != (x + w / 2, y + h / 2):
                        snap.append_color(EDGE_DARK, rect(hx - 4, hy - 4, 8, 8))
                        snap.append_color(WHITE, rect(hx - 3, hy - 3, 6, 6))

        # Size of the result in real pixels, at the selection's top-left corner.
        if app.anchor(app.sel[0], app.sel[1]) is self:
            lx, ly = (part[0], part[1]) if part else (clamp(x, 0, W), clamp(y, 0, H))
            pw, ph = app.plan()[1:3]
            self.label(snap, f"{pw} × {ph}", lx, ly - 5, above=True, fallback=(lx + 5, ly + 5))

        if app.bars_visible():
            lay = app.layout()
            if lay["canvas"] is self:
                for bar, buttons in (("tools", "tool_buttons"), ("actions", "action_buttons")):
                    bx, by, bw, bh = lay[bar]
                    cr = snap.append_cairo(rect(bx - ox, by - oy, bw, bh))
                    cr.translate(-ox, -oy)
                    draw_bar(cr, lay[bar], lay[buttons], app.hover, app.tool, app.color)
                if "palette" in lay:
                    px, py, pw, ph = lay["palette"]
                    cr = snap.append_cairo(rect(px - ox - 2, py - oy - 2, pw + 4, ph + 4))
                    cr.translate(-ox, -oy)
                    draw_palette(cr, lay["palette"], lay["swatches"], app.color)
                elif app.hover:
                    self.tooltip(snap, lay)

        # Stroke-width preview under the pointer after scrolling.
        if app.pointer and app.pointer_canvas is self and GLib.get_monotonic_time() < app.hint_until:
            px, py = app.pointer[0] - ox, app.pointer[1] - oy
            size = {"marker": marker_width(app.width), "text": text_px(app.width)}.get(app.tool, app.width)
            r = size / 2
            cr = snap.append_cairo(rect(px - r - 3, py - r - 3, 2 * r + 6, 2 * r + 6))
            cr.arc(px, py, r, 0, 2 * math.pi)
            cr.set_source_rgba(*app.color, 0.85)
            cr.fill_preserve()
            cr.set_source_rgba(1, 1, 1, 0.9)
            cr.set_line_width(1)
            cr.stroke()

    def label(self, snap, text, x, y, above=False, fallback=None):
        """A small dark text box with its top-left (or bottom-left, if `above`) at local (x, y)."""
        layout = self.create_pango_layout(text)
        layout.set_font_description(Pango.FontDescription.from_string("Sans 9"))
        tw, th = layout.get_pixel_size()
        bw, bh = tw + 12, th + 6
        if above:
            y -= bh
        if fallback and y < 0:
            x, y = fallback
        x = clamp(x, 0, max(0, self.get_width() - bw))
        y = clamp(y, 0, max(0, self.get_height() - bh))
        snap.append_color(LABEL_BG, rect(x, y, bw, bh))
        snap.save()
        snap.translate(Graphene.Point().init(x + 6, y + 3))
        snap.append_layout(layout, WHITE)
        snap.restore()

    def tooltip(self, snap, lay):
        name = self.app.hover
        for n, bx, by in lay["tool_buttons"]:
            if n == name:
                # Beside the bar, on whichever side has room.
                layout = self.create_pango_layout(TIPS[name])
                layout.set_font_description(Pango.FontDescription.from_string("Sans 9"))
                width = layout.get_pixel_size()[0] + 12
                tx, tw = lay["tools"][0] - self.ox, lay["tools"][2]
                x = tx + tw + 4 if tx + tw + 4 + width <= self.get_width() else tx - 4 - width
                self.label(snap, TIPS[name], x, by - self.oy + 4)
        for n, bx, by in lay["action_buttons"]:
            if n == name:
                ay, ah = lay["actions"][1] - self.oy, lay["actions"][3]
                if ay + ah + 4 + 24 <= self.get_height():
                    self.label(snap, TIPS[name], bx - self.ox, ay + ah + 4)
                else:
                    self.label(snap, TIPS[name], bx - self.ox, ay - 4, above=True)


# ── Application ──────────────────────────────────────────────────────────────


class App:
    """The selection, the drawings and the tools, shared by every monitor's canvas."""

    def __init__(self, lock=None):
        self.lock = lock
        self.loop = GLib.MainLoop()
        self.canvases = []
        self.windows = []
        self.key_controllers = []
        # Everything below is in global layout coordinates (logical pixels).
        self.sel = None        # (x, y, w, h)
        self.anns = []         # finished annotations
        self.cur = None        # annotation being dragged out
        self.edit = None       # text annotation being typed
        self.drag = None       # ("select" | "move" | "resize" | "draw", start, selection before, ...)
        self.hover = None      # toolbar button under the pointer
        self.palette = False
        self.pointer = None
        self.pointer_canvas = None
        self.hint_until = 0    # stroke-width preview after scrolling
        self.tool = None
        self.color = PALETTE[0]
        self.width = 3
        # Compose / dead keys for the text tool; attached only while typing,
        # otherwise it would swallow the single-letter tool shortcuts.
        self.im = Gtk.IMContextSimple()
        self.im.connect("commit", self.on_text)

    def add_monitor(self, monitor, texture):
        geometry = monitor.get_geometry()
        canvas = Canvas(self, texture, geometry.x, geometry.y)
        win = Gtk.Window(decorated=False, child=canvas)
        LayerShell.init_for_window(win)
        LayerShell.set_namespace(win, NAMESPACE)
        LayerShell.set_layer(win, LayerShell.Layer.OVERLAY)
        LayerShell.set_monitor(win, monitor)
        for edge in (LayerShell.Edge.TOP, LayerShell.Edge.BOTTOM, LayerShell.Edge.LEFT, LayerShell.Edge.RIGHT):
            LayerShell.set_anchor(win, edge, True)
        LayerShell.set_exclusive_zone(win, -1)  # cover the bar too
        LayerShell.set_keyboard_mode(win, LayerShell.KeyboardMode.EXCLUSIVE)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self.on_key)
        win.add_controller(keys)
        self.canvases.append(canvas)
        self.windows.append(win)
        self.key_controllers.append(keys)
        win.present()

    def redraw(self):
        for c in self.canvases:
            c.queue_draw()

    def changed(self):
        """The finished annotations changed: every monitor re-renders its layer."""
        for c in self.canvases:
            c.layer_stale = True
        self.redraw()

    # Geometry ---------------------------------------------------------------

    def canvas_at(self, x, y):
        for c in self.canvases:
            x0, y0, x1, y1 = c.bounds()
            if x0 <= x < x1 and y0 <= y < y1:
                return c
        return None

    def extent(self):
        """Bounding box of all monitors."""
        boxes = [c.bounds() for c in self.canvases]
        return min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)

    def snap(self, x, y):
        """Move a point onto the pixel grid of the monitor it is on."""
        c = self.canvas_at(x, y)
        if c is None:
            return half_up(x), half_up(y)
        s = c.scale
        return half_up((x - c.ox) * s) / s + c.ox, half_up((y - c.oy) * s) / s + c.oy

    def set_sel(self, x0, y0, x1, y1):
        """Set the selection from two corners, each on its monitor's pixel grid."""
        ex0, ey0, ex1, ey1 = self.extent()
        x0, x1 = sorted((clamp(x0, ex0, ex1), clamp(x1, ex0, ex1)))
        y0, y1 = sorted((clamp(y0, ey0, ey1), clamp(y1, ey0, ey1)))
        (x0, y0), (x1, y1) = self.snap(x0, y0), self.snap(x1, y1)
        self.sel = (x0, y0, x1 - x0, y1 - y0)

    def select_monitor(self, canvas):
        x0, y0, x1, y1 = canvas.bounds()
        self.sel = (x0, y0, x1 - x0, y1 - y0)

    def anchor(self, x, y):
        """The monitor that shows a piece of UI belonging at (x, y)."""
        c = self.canvas_at(x, y)
        if c:
            return c
        # No monitor there (they differ in height): the one showing most of the selection.
        best, most = None, 0
        for c in self.canvases:
            part = c.clip(*self.sel)
            area = (part[2] - part[0]) * (part[3] - part[1]) if part else 0
            if area > most:
                best, most = c, area
        return best or self.pointer_canvas or self.canvases[0]

    def plan(self):
        """How the selection becomes an image: (scale, width, height, monitors, complete).

        The result is as sharp as the sharpest monitor in it; a monitor with a
        smaller scale is enlarged to match. `complete` is False when part of
        the selection is on no monitor at all.
        """
        x, y, w, h = self.sel
        parts, covered = [], 0
        for c in self.canvases:
            part = c.clip(x, y, w, h)
            if part:
                parts.append(c)
                covered += (part[2] - part[0]) * (part[3] - part[1])
        scale = max((c.scale for c in parts), default=1)
        return scale, max(1, half_up(w * scale)), max(1, half_up(h * scale)), parts, covered >= w * h - 0.5

    def render(self):
        """The selection with its drawings, at the captures' full resolution."""
        x, y, w, h = self.sel
        scale, pw, ph, parts, complete = self.plan()
        out = cairo.ImageSurface(cairo.FORMAT_RGB24 if complete else cairo.FORMAT_ARGB32, pw, ph)
        cr = cairo.Context(out)
        for c in parts:
            x0, y0, x1, y1 = c.clip(x, y, w, h)
            factor = scale / c.scale
            cr.save()
            left, top = half_up((x0 + c.ox - x) * scale), half_up((y0 + c.oy - y) * scale)
            right, bottom = half_up((x1 + c.ox - x) * scale), half_up((y1 + c.oy - y) * scale)
            cr.rectangle(left, top, right - left, bottom - top)
            cr.clip()
            if abs(factor - 1) < 1e-6:
                # Same scale as the result: copy pixel for pixel.
                cr.set_source_surface(c.frame(), half_up((c.ox - x) * scale), half_up((c.oy - y) * scale))
                cr.get_source().set_filter(cairo.FILTER_NEAREST)
            else:
                cr.translate((c.ox - x) * scale, (c.oy - y) * scale)
                cr.scale(factor, factor)
                cr.set_source_surface(c.frame(), 0, 0)
                cr.get_source().set_extend(cairo.EXTEND_PAD)  # no dark fringe along the enlarged edge
            cr.paint()
            cr.restore()
        cr.scale(scale, scale)
        cr.translate(-x, -y)
        for a in self.anns:
            draw_ann(cr, a)
        out.flush()
        return out

    def bars_visible(self):
        return self.sel is not None and not (self.drag and self.drag[0] == "select")

    def layout(self):
        """Place the two toolbars (and the palette) around the selection.

        Like Lightshot: actions under the bottom-right corner, tools along the
        right edge; each moves to the other side, then inside, when the
        selection leaves no room. They stay on the monitor that holds the
        selection's bottom-right corner.
        """
        gx, gy, gw, gh = self.sel
        c = self.anchor(gx + gw - 0.01, gy + gh - 0.01)
        W, H = c.get_width(), c.get_height()
        # Work in that monitor's own coordinates, around the part of the
        # selection it shows.
        x, y = clamp(gx - c.ox, 0, W), clamp(gy - c.oy, 0, H)
        w, h = clamp(gx + gw - c.ox, 0, W) - x, clamp(gy + gh - c.oy, 0, H) - y
        step = BTN + PAD
        aw, ah = len(ACTIONS) * step + PAD, BTN + 2 * PAD
        tw, th = BTN + 2 * PAD, len(TOOLS) * step + PAD

        ax, ay = x + w - aw, y + h + GAP
        if ay + ah > H:
            ay = y - GAP - ah
            if ay < 0:
                ax, ay = x + w - aw - GAP, y + h - ah - GAP
        tx, ty = x + w + GAP, y + h - th
        if tx + tw > W:
            tx = x - GAP - tw
            if tx < 0:
                tx, ty = x + w - tw - GAP, y + h - th - GAP
        ax, ay = clamp(ax, 0, W - aw), clamp(ay, 0, H - ah)
        tx, ty = clamp(tx, 0, W - tw), clamp(ty, 0, H - th)
        if tx < ax + aw and ax < tx + tw and ty < ay + ah and ay < ty + th:
            ty = ay - GAP - th if ay - GAP - th >= 0 else clamp(ay + ah + GAP, 0, H - th)

        ax, ay, tx, ty = ax + c.ox, ay + c.oy, tx + c.ox, ty + c.oy  # back to global
        lay = {
            "canvas": c,
            "actions": (ax, ay, aw, ah),
            "tools": (tx, ty, tw, th),
            "action_buttons": [(n, ax + PAD + i * step, ay + PAD) for i, (n, _, _) in enumerate(ACTIONS)],
            "tool_buttons": [(n, tx + PAD, ty + PAD + i * step) for i, (n, _, _) in enumerate(TOOLS)],
        }
        if self.palette:
            sstep = SWATCH + PAD
            rows = math.ceil(len(PALETTE) / PALETTE_COLS)
            pw, ph = PALETTE_COLS * sstep + PAD, rows * sstep + PAD
            px = tx + tw + 4
            if px + pw > c.ox + W:
                px = tx - 4 - pw
            py = clamp(ty + PAD + [n for n, _, _ in TOOLS].index("color") * step, c.oy, c.oy + H - ph)
            lay["palette"] = (px, py, pw, ph)
            lay["swatches"] = [
                (color, px + PAD + (i % PALETTE_COLS) * sstep, py + PAD + (i // PALETTE_COLS) * sstep)
                for i, color in enumerate(PALETTE)
            ]
        return lay

    def hit(self, x, y):
        """What is under (x, y): a button, a swatch, an edge, the selection or nothing."""
        if self.sel is None:
            return "outside", None
        if self.bars_visible():
            lay = self.layout()
            for color, sx, sy in lay.get("swatches", ()):
                if sx <= x < sx + SWATCH and sy <= y < sy + SWATCH:
                    return "swatch", color
            for name, bx, by in lay["tool_buttons"] + lay["action_buttons"]:
                if bx <= x < bx + BTN and by <= y < by + BTN:
                    return "button", name
            for key in ("palette", "tools", "actions"):
                bx, by, bw, bh = lay.get(key, (0, 0, 0, 0))
                if bx <= x < bx + bw and by <= y < by + bh:
                    return "bar", None
        x0, y0, w, h = self.sel
        x1, y1 = x0 + w, y0 + h
        if x0 - EDGE_OUT <= x <= x1 + EDGE_OUT and y0 - EDGE_OUT <= y <= y1 + EDGE_OUT:
            ex = -1 if x <= x0 + EDGE_IN else 1 if x >= x1 - EDGE_IN else 0
            ey = -1 if y <= y0 + EDGE_IN else 1 if y >= y1 - EDGE_IN else 0
            if ex or ey:
                return "edge", (ex, ey)
            return "inside", None
        return "outside", None

    # Pointer ----------------------------------------------------------------

    def press(self, x, y):
        if self.edit:
            self.commit_edit()
        kind, arg = self.hit(x, y)
        if kind == "button":
            self.button(arg)
            return
        if kind == "swatch":
            self.color = arg
        was_open, self.palette = self.palette, False
        if kind in ("swatch", "bar") or (was_open and kind != "outside"):
            self.redraw()
            return
        if kind == "edge":
            self.drag = ("resize", (x, y), self.sel, arg)
        elif kind == "inside" and self.tool is None:
            self.drag = ("move", (x, y), self.sel)
        elif kind == "inside" and self.tool == "text":
            self.begin_edit(x, y)
        elif kind == "inside":
            pts = [(x, y)] if self.tool in ("pen", "marker") else [(x, y), (x, y)]
            self.cur = Ann(self.tool, self.color, self.width, pts)
            self.drag = ("draw",)
        else:
            self.drag = ("select", (x, y), self.sel)  # keep the old one: a bare click restores it
            self.sel = (x, y, 0, 0)
        self.redraw()

    def drag_to(self, x, y, shift=False):
        if not self.drag:
            return
        self.pointer = (x, y)
        mode = self.drag[0]
        if mode == "draw":
            a = self.cur
            if a.kind in ("pen", "marker"):
                if math.hypot(x - a.pts[-1][0], y - a.pts[-1][1]) >= 1:
                    a.pts.append((x, y))
            else:
                a.pts[1] = snap_angle(a.pts[0], (x, y), a.kind == "rect") if shift else (x, y)
        elif mode == "select":
            self.set_sel(*self.drag[1], x, y)
        else:
            (sx, sy), (ox, oy, w, h) = self.drag[1], self.drag[2]
            dx, dy = x - sx, y - sy
            if mode == "move":
                ex0, ey0, ex1, ey1 = self.extent()
                nx, ny = clamp(ox + dx, ex0, ex1 - w), clamp(oy + dy, ey0, ey1 - h)
                self.set_sel(nx, ny, nx + w, ny + h)
            else:
                ex, ey = self.drag[3]
                self.set_sel(
                    ox + (dx if ex < 0 else 0), oy + (dy if ey < 0 else 0),
                    ox + w + (dx if ex > 0 else 0), oy + h + (dy if ey > 0 else 0),
                )
        self.redraw()

    def release(self):
        drag, self.drag = self.drag, None
        if not drag:
            return
        if drag[0] == "select" and (self.sel[2] < 3 or self.sel[3] < 3):
            self.sel = drag[2]
        elif drag[0] == "draw":
            a, self.cur = self.cur, None
            if a.kind in ("pen", "marker") or math.dist(*a.pts) >= 2:
                self.anns.append(a)
                self.changed()
        self.update_hover()
        self.redraw()

    def motion(self, canvas, x, y):
        self.pointer = (x, y)
        # During a drag the events still come from the monitor it began on.
        self.pointer_canvas = self.canvas_at(x, y) or canvas
        if not self.drag:
            self.update_hover()

    def leave(self, canvas):
        if self.pointer_canvas is canvas and not self.drag:
            self.pointer = None
            if self.hover:
                self.hover = None
                self.redraw()

    def update_hover(self):
        if self.pointer is None:
            return
        kind, arg = self.hit(*self.pointer)
        hover = arg if kind == "button" else None
        if hover != self.hover:
            self.hover = hover
            self.redraw()
        if kind in ("button", "swatch", "bar"):
            cursor = "default"
        elif kind == "edge":
            cursor = RESIZE_CURSORS[arg]
        elif kind == "inside" and self.tool is None:
            cursor = "move"
        elif kind == "inside" and self.tool == "text":
            cursor = "text"
        else:
            cursor = "crosshair"
        if self.pointer_canvas:
            self.pointer_canvas.set_cursor_from_name(cursor)

    def scroll(self, dy):
        self.width = clamp(self.width + (1 if dy < 0 else -1), MIN_WIDTH, MAX_WIDTH)
        if self.edit:
            self.edit.width = self.width
        # Show the new size under the pointer for a moment.
        self.hint_until = GLib.get_monotonic_time() + 700_000
        GLib.timeout_add(720, self.redraw)
        self.redraw()

    # Tools and text ---------------------------------------------------------

    def set_typing(self, on):
        for keys in self.key_controllers:
            keys.set_im_context(self.im if on else None)
        self.im.reset()

    def set_tool(self, tool):
        if self.edit:
            self.commit_edit()
        self.tool = None if tool == self.tool else tool
        self.palette = False
        self.update_hover()
        self.redraw()

    def button(self, name):
        """A toolbar button was clicked."""
        if name == "color":
            self.palette = not self.palette
            self.redraw()
        elif name == "undo":
            self.undo()
        elif name == "close":
            self.quit()
        elif name in ("copy", "save"):
            self.finish(name)
        else:
            self.set_tool(name)

    def undo(self):
        if self.edit:
            self.cancel_edit()
        elif self.anns:
            self.anns.pop()
            self.changed()

    def begin_edit(self, x, y):
        self.edit = Ann("text", self.color, self.width, [(x, y - text_px(self.width) * 0.7)])
        self.set_typing(True)

    def commit_edit(self):
        a, self.edit = self.edit, None
        self.set_typing(False)
        if a.text.strip():
            self.anns.append(a)
        self.changed()

    def cancel_edit(self):
        self.edit = None
        self.set_typing(False)
        self.redraw()

    def on_text(self, im, text):
        if self.edit:
            self.edit.text += text
            self.redraw()

    def on_key(self, controller, keyval, keycode, state):
        ctrl = state & Gdk.ModifierType.CONTROL_MASK
        shift = state & Gdk.ModifierType.SHIFT_MASK
        letter = chr(Gdk.keyval_to_unicode(Gdk.keyval_to_lower(keyval)) or 0)
        if not "a" <= letter <= "z":
            letter = KEYCODES.get(keycode)

        if keyval == Gdk.KEY_Escape:
            if self.edit:
                self.cancel_edit()
            elif self.palette:
                self.palette = False
            else:
                self.quit()
        elif keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            if self.edit and shift:
                self.edit.text += "\n"
            elif self.edit:
                self.commit_edit()
            else:
                self.finish("copy")
        elif self.edit and keyval == Gdk.KEY_BackSpace:
            self.edit.text = self.edit.text[:-1]
        elif ctrl and letter == "c":
            self.finish("copy")
        elif ctrl and letter == "s":
            self.finish("save-as" if shift else "save")
        elif ctrl and letter == "z":
            self.undo()
        elif ctrl and letter == "a":
            self.select_monitor(self.pointer_canvas or self.canvases[0])
        elif self.edit or ctrl:
            return False
        elif letter in TOOL_KEYS:
            self.set_tool(TOOL_KEYS[letter])
        elif self.sel and keyval in (Gdk.KEY_Left, Gdk.KEY_Right, Gdk.KEY_Up, Gdk.KEY_Down):
            step = 10 if shift else 1
            dx = {Gdk.KEY_Left: -step, Gdk.KEY_Right: step}.get(keyval, 0)
            dy = {Gdk.KEY_Up: -step, Gdk.KEY_Down: step}.get(keyval, 0)
            x, y, w, h = self.sel
            ex0, ey0, ex1, ey1 = self.extent()
            x, y = clamp(x + dx, ex0, ex1 - w), clamp(y + dy, ey0, ey1 - h)
            self.set_sel(x, y, x + w, y + h)
        else:
            return False
        self.redraw()
        return True

    # Output -----------------------------------------------------------------

    def close_overlay(self):
        for win in self.windows:
            win.set_visible(False)
        Gdk.Display.get_default().flush()
        if self.lock:
            self.lock.close()  # the next Print may start while this one still writes its PNG
            self.lock = None

    def quit(self):
        self.close_overlay()
        self.loop.quit()

    def finish(self, action):
        if self.sel is None:
            self.select_monitor(self.pointer_canvas or self.canvases[0])
        if self.edit:
            self.commit_edit()
        image = self.render()
        # Take the overlay down first; encoding the PNG is the slow part.
        self.close_overlay()
        if action == "save-as":
            dialog = Gtk.FileDialog(title="Save screenshot", initial_name=time.strftime(SAVE_NAME))
            dialog.set_initial_folder(Gio.File.new_for_path(self.save_dir()))
            dialog.save(None, None, self.on_save_as, image)
        else:
            GLib.idle_add(self.deliver, action, image)

    @staticmethod
    def save_dir():
        pictures = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_PICTURES)
        path = os.path.join(pictures or os.path.expanduser("~/Pictures"), "Screenshots")
        os.makedirs(path, exist_ok=True)
        return path

    def deliver(self, action, image):
        try:
            if action == "copy":
                # wl-copy keeps serving the image after this process is gone.
                with subprocess.Popen(["wl-copy", "--type", "image/png"], stdin=subprocess.PIPE) as proc:
                    image.write_to_png(proc.stdin)
            else:
                self.write(image, os.path.join(self.save_dir(), time.strftime(SAVE_NAME)))
        except Exception as err:  # the overlay is gone, so say it somewhere visible
            notify("Screenshot failed", str(err), "dialog-error")
        self.loop.quit()
        return GLib.SOURCE_REMOVE

    def on_save_as(self, dialog, result, image):
        try:
            path = dialog.save_finish(result).get_path()
        except GLib.Error:  # dismissed
            path = None
        if path:
            try:
                self.write(image, path)
            except Exception as err:
                notify("Screenshot failed", str(err), "dialog-error")
        self.loop.quit()

    @staticmethod
    def write(image, path):
        image.write_to_png(path)
        notify("Screenshot saved", path, path)


def main(capture):
    lock, tmp, jobs = capture
    try:
        Gtk.init()
        app = App(lock)
        for monitor in Gdk.Display.get_default().get_monitors():
            path, proc = jobs.get(monitor.get_connector(), (None, None))
            if proc and proc.wait() == 0:
                app.add_monitor(monitor, load_ppm(path))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if not app.canvases:
        notify("Screenshot failed", "grim could not capture any monitor", "dialog-error")
        return 1
    app.loop.run()
    return 0


if __name__ == "__main__":
    sys.exit(main(CAPTURE))
