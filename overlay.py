#!/usr/bin/env python3
"""Floating voice HUD for Freedive (GTK4 + gtk4-layer-shell + Cairo).

The Freedive session process launches this on the Wayland desktop and feeds
it newline-delimited JSON on stdin:

  {"type":"state","name":"connecting|listening|working|ended","tool":"..."}
  {"type":"level","mic":0.0,"out":0.0}
  {"type":"transcript","user":"...","gemini":"..."}
  {"type":"annotation","x":400,"y":300,"label":"Save button"}

Visual design:
  * Collapsed by default: a compact, softly squared black voice pill at
    bottom-center with a dot-matrix voice waveform. The dots stay calm at
    idle and bloom easily when your voice or Gemini's voice is present.
  * Click the pill to unfold it into a small poster-like art card: a striped
    sunset, drifting contour-wave ridges, stars and grain. The poster reacts
    strongly to whoever is talking (pulsing sun, glowing stars, lift and
    ripple in the ridges), with the live transcript and squared pause/stop
    stamps on top. The voice pill and status tag are hidden while open;
    clicking outside the card collapses it again.
  * Subtle synthesized UI sounds play when the pill opens or closes, when the
    session starts or stops, and when paused or resumed.
  * Colors follow the current Omarchy theme (colors.toml), reloading live when
    the theme changes.
  * Annotations draw a temporary glowing ring + label on the focused monitor.

Exits cleanly when stdin closes.
"""
from __future__ import annotations

import contextlib
import json
import math
import os
import signal
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path

_APP_DIR = Path(__file__).resolve().parent
if str(_APP_DIR) not in sys.path:
    sys.path.insert(0, str(_APP_DIR))
import chimes  # noqa: E402 - local helper beside this script

# gtk4-layer-shell must be loaded before libwayland-client for the protocol to
# bind. Re-exec once with it preloaded so `python3 overlay.py` just works.
_PRELOAD = "/usr/lib/libgtk4-layer-shell.so"
if os.path.exists(_PRELOAD) and _PRELOAD not in os.environ.get("LD_PRELOAD", ""):
    _env = dict(os.environ)
    _env["LD_PRELOAD"] = (_PRELOAD + " " + _env.get("LD_PRELOAD", "")).strip()
    os.execve(
        sys.executable,
        [sys.executable, os.path.abspath(__file__), *sys.argv[1:]],
        _env,
    )

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
gi.require_version("Gtk4LayerShell", "1.0")

from gi.repository import Gdk, Gio, GLib, Gtk, Gtk4LayerShell, Pango, PangoCairo  # noqa: E402

# Defaults; the real values can be overridden live in
# ~/.config/freedive/overlay.toml (width, height, opacity, motion, accent).
DEFAULT_WIDTH = 610.0
DEFAULT_HEIGHT = 118.0
CARD_MARGIN_X = 14.0
CARD_MARGIN_TOP = 14.0
CARD_MARGIN_BOTTOM = 16.0
CARD_RADIUS = 24.0
TEXT_LEFT_REL = 34.0
USER_TOP_REL = 13.0
GEMINI_TOP_REL = 39.0
CONTROL_TOP_REL = 25.0
CONTROL_RADIUS = 11.5
PAUSE_FROM_RIGHT = 59.0
STOP_FROM_RIGHT = 25.0

UI_FONT = "Adwaita Sans"
MONO_FONT = "JetBrainsMono Nerd Font"

TOOL_STATUS = {
    "screenshot": "LOOKING",
    "type_text": "TYPING",
    "click": "CLICKING",
    "move_mouse": "POINTING",
    "scroll": "SCROLLING",
    "press_keys": "PRESSING",
    "run_command": "RUNNING",
    "list_windows": "CHECKING",
    "focus_window": "SWITCHING",
    "window_action": "MANAGING",
    "clipboard": "CLIPBOARD",
    "point_at": "POINTING",
    "save_memory": "REMEMBERING",
    "read_memory": "REMEMBERING",
}


def rgba(cr, color, alpha=1.0):
    cr.set_source_rgba(color[0] / 255.0, color[1] / 255.0, color[2] / 255.0, alpha)


def mix(a, b, t):
    t = max(0.0, min(1.0, t))
    return tuple(a[i] + (b[i] - a[i]) * t for i in range(3))


def dist2(a, b):
    return sum((a[i] - b[i]) ** 2 for i in range(3))


def lerp(a, b, t):
    return a + (b - a) * t


def rounded_rect(cr, x, y, w, h, r):
    r = min(r, w / 2.0, h / 2.0)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2.0, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2.0)
    cr.arc(x + r, y + h - r, r, math.pi / 2.0, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3.0 * math.pi / 2.0)
    cr.close_path()


def font_desc(family, px, weight=Pango.Weight.NORMAL):
    fd = Pango.FontDescription(family)
    fd.set_absolute_size(px * Pango.SCALE)
    fd.set_weight(weight)
    return fd


def make_layout(cr, text, family, px, weight=Pango.Weight.NORMAL, width=None, wrap=False, ellipsize=None):
    layout = PangoCairo.create_layout(cr)
    layout.set_font_description(font_desc(family, px, weight))
    layout.set_text(text, -1)
    if width is not None:
        layout.set_width(int(width * Pango.SCALE))
        if wrap:
            layout.set_wrap(Pango.WrapMode.WORD_CHAR)
        else:
            layout.set_single_paragraph_mode(True)
            layout.set_ellipsize(ellipsize or Pango.EllipsizeMode.START)
    return layout


def ease_out_cubic(t):
    t = max(0.0, min(1.0, t))
    return 1.0 - (1.0 - t) ** 3


def smoothstep(edge0, edge1, x):
    if edge1 <= edge0:
        return 0.0 if x < edge0 else 1.0
    t = max(0.0, min(1.0, (x - edge0) / (edge1 - edge0)))
    return t * t * (3.0 - 2.0 * t)


DEBUG = bool(os.environ.get("FREEDIVE_OVERLAY_DEBUG") or os.environ.get("GEMINI_OVERLAY_DEBUG"))
SOUND_SILENT = os.environ.get("FREEDIVE_OVERLAY_SILENT", "").lower() not in ("", "0", "false", "no")


def dbg(*args):
    if DEBUG:
        print("overlay:", *args, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- #
# Omarchy theme palette
# --------------------------------------------------------------------------- #
def theme_colors_path():
    override = os.environ.get("FREEDIVE_THEME_FILE") or os.environ.get("GEMINI_LIVE_THEME_FILE")
    if override:
        return Path(override)
    state = Path.home() / ".local/state/omarchy/current/theme/colors.toml"
    if state.exists():
        return state
    return Path.home() / ".config/omarchy/current/theme/colors.toml"


def parse_color(value, fallback):
    if isinstance(value, str):
        text = value.strip().lstrip("#")
        try:
            if len(text) >= 6:
                return (int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16))
            if len(text) == 3:
                return tuple(int(c * 2, 16) for c in text)
        except ValueError:
            pass
    return fallback


def luminance(color):
    r, g, b = (c / 255.0 for c in color)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _clamp_float(value, default, lo, hi):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number):
        return default
    return max(lo, min(hi, number))


def load_overlay_config(path):
    raw = {}
    with contextlib.suppress(Exception):
        if path.exists():
            with open(path, "rb") as handle:
                data = tomllib.load(handle)
                if isinstance(data, dict):
                    raw = data
    accent = raw.get("accent")
    accent = parse_color(accent, None) if isinstance(accent, str) else None
    opacity = None
    if raw.get("opacity") is not None:
        opacity = _clamp_float(raw.get("opacity"), 0.94, 0.55, 1.0)
    return {
        "accent": accent,
        "opacity": opacity,
        "motion": _clamp_float(raw.get("motion", 1.0), 1.0, 0.2, 2.0),
        "width": _clamp_float(raw.get("width", DEFAULT_WIDTH), DEFAULT_WIDTH, 430.0, 880.0),
        "height": _clamp_float(raw.get("height", DEFAULT_HEIGHT), DEFAULT_HEIGHT, 96.0, 176.0),
        "sound": bool(raw.get("sound", True)),
    }


def load_palette(path, overlay_cfg=None):
    raw = {}
    with contextlib.suppress(Exception):
        with open(path, "rb") as handle:
            data = tomllib.load(handle)
            if isinstance(data, dict):
                raw = data
    bg = parse_color(raw.get("background"), (18, 16, 28))
    light = luminance(bg) > 0.55
    fg_raw = raw.get("bright_foreground") or raw.get("foreground")
    fg = parse_color(fg_raw, (238, 232, 225) if not light else (26, 34, 32))
    fg_base = parse_color(raw.get("foreground"), fg)
    deep_default = mix(bg, (0, 0, 0), 0.16 if not light else 0.06)
    bg_deep = parse_color(raw.get("darker_background"), deep_default)
    accent = parse_color(raw.get("accent"), parse_color(raw.get("blue"), (225, 90, 72)))
    if overlay_cfg and overlay_cfg.get("accent"):
        accent = overlay_cfg["accent"]
    cyan_hi = parse_color(raw.get("bright_cyan"), parse_color(raw.get("cyan"), parse_color(raw.get("blue"), (110, 190, 210))))
    cyan = parse_color(raw.get("cyan"), cyan_hi)
    blue = parse_color(raw.get("bright_blue"), parse_color(raw.get("blue"), cyan))
    yellow = parse_color(raw.get("bright_yellow"), parse_color(raw.get("yellow"), accent))
    magenta = parse_color(raw.get("bright_magenta"), parse_color(raw.get("magenta"), cyan))
    green = parse_color(raw.get("bright_green"), parse_color(raw.get("green"), cyan))
    red = parse_color(raw.get("bright_red"), parse_color(raw.get("red"), accent))
    candidates = [yellow, magenta, cyan_hi, cyan, green, blue, red]
    accent2 = max(candidates, key=lambda c: dist2(c, accent))
    if dist2(accent2, accent) < 2500:
        accent2 = cyan_hi
    if light:
        card_top = mix(bg, (255, 255, 255), 0.42)
        card_mid = bg
        card_bottom = mix(bg, bg_deep, 0.7)
    else:
        card_top = mix(bg, fg, 0.055)
        card_mid = bg
        card_bottom = bg_deep
    return {
        "bg": bg,
        "bg_deep": bg_deep,
        "fg": fg,
        "fg_base": fg_base,
        "fg_primary": fg if not light else fg_base,
        "fg_soft": mix(fg_base, bg, 0.24),
        "fg_muted": mix(fg_base, bg, 0.44),
        "fg_faint": mix(fg_base, bg, 0.58),
        "accent": accent,
        "accent2": accent2,
        "cyan": cyan,
        "cyan_hi": cyan_hi,
        "blue": blue,
        "yellow": yellow,
        "magenta": magenta,
        "green": green,
        "red": red,
        "card_top": card_top,
        "card_mid": card_mid,
        "card_bottom": card_bottom,
        "card_opacity": (overlay_cfg or {}).get("opacity"),
        "is_light": light,
    }


def overlay_config_path():
    override = os.environ.get("FREEDIVE_OVERLAY_CONFIG") or os.environ.get("GEMINI_LIVE_OVERLAY_CONFIG")
    if override:
        return Path(override)
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    current = Path(base) / "freedive" / "overlay.toml"
    legacy = Path(base) / "gemini-live" / "overlay.toml"
    if current.exists():
        return current
    return legacy if legacy.exists() else current


def focused_monitor_origin():
    try:
        out = subprocess.check_output(
            ["hyprctl", "monitors", "-j"],
            timeout=0.6,
            stderr=subprocess.DEVNULL,
        )
        for monitor in json.loads(out.decode("utf-8", errors="replace")):
            if monitor.get("focused"):
                return float(monitor.get("x", 0)), float(monitor.get("y", 0))
    except Exception:
        pass
    return 0.0, 0.0


# --------------------------------------------------------------------------- #
# Screen annotations (rings / labels)
# --------------------------------------------------------------------------- #
class AnnotationOverlay:
    DURATION = 3.2

    def __init__(self, app, palette_getter):
        self.app = app
        self.palette_getter = palette_getter
        self.window = None
        self.area = None
        self.x = 0.0
        self.y = 0.0
        self.label = ""
        self.start = 0.0
        self.active = False
        self.ticking = False

    def show(self, event):
        self.ensure_window()
        try:
            x = float(event.get("x", 0))
            y = float(event.get("y", 0))
        except (TypeError, ValueError):
            return
        ox, oy = focused_monitor_origin()
        self.x = x - ox
        self.y = y - oy
        self.label = str(event.get("label") or "").strip()[:40]
        self.start = time.monotonic()
        self.active = True
        if self.window is not None:
            self.window.present()
        if self.area is not None:
            self.area.queue_draw()
        if not self.ticking and self.area is not None:
            self.ticking = True
            self.area.add_tick_callback(self.tick)

    def refresh(self):
        if self.active and self.area is not None:
            self.area.queue_draw()

    def ensure_window(self):
        if self.window is not None:
            return
        win = Gtk.ApplicationWindow(application=self.app)
        win.set_title("Freedive Annotation")
        win.add_css_class("annotation-overlay")
        Gtk4LayerShell.init_for_window(win)
        Gtk4LayerShell.set_namespace(win, "freedive-annotation")
        Gtk4LayerShell.set_layer(win, Gtk4LayerShell.Layer.OVERLAY)
        for edge in (
            Gtk4LayerShell.Edge.LEFT,
            Gtk4LayerShell.Edge.RIGHT,
            Gtk4LayerShell.Edge.TOP,
            Gtk4LayerShell.Edge.BOTTOM,
        ):
            Gtk4LayerShell.set_anchor(win, edge, True)
            Gtk4LayerShell.set_margin(win, edge, 0)
        Gtk4LayerShell.set_keyboard_mode(win, Gtk4LayerShell.KeyboardMode.NONE)
        Gtk4LayerShell.set_exclusive_zone(win, -1)
        area = Gtk.DrawingArea()
        area.set_hexpand(True)
        area.set_vexpand(True)
        area.set_can_target(False)
        area.set_draw_func(self.draw)
        win.set_child(area)
        # A tiny default size lets gtk4-layer-shell stretch the surface across
        # all four anchors; without it the window stays a 200x200 corner box.
        win.set_default_size(10, 10)
        win.connect("realize", self.on_realize)
        self.window = win
        self.area = area

    def on_realize(self, win):
        surface = win.get_surface()
        if surface is not None:
            with contextlib.suppress(Exception):
                surface.set_input_region(cairo.Region())

    def tick(self, _area, _clock):
        if not self.active:
            self.ticking = False
            return False
        if time.monotonic() - self.start >= self.DURATION:
            self.active = False
            self.ticking = False
            if self.area is not None:
                self.area.queue_draw()
            if self.window is not None:
                self.window.set_visible(False)
            return False
        if self.area is not None:
            self.area.queue_draw()
        return True

    def draw(self, _area, cr, width, height):
        if not self.active:
            return
        elapsed = time.monotonic() - self.start
        fade_in = min(1.0, elapsed / 0.18)
        fade_out = min(1.0, max(0.0, (self.DURATION - elapsed) / 0.55))
        alpha = max(0.0, min(fade_in, fade_out))
        if alpha <= 0.0:
            return
        pal = self.palette_getter()
        accent = pal["accent"]
        accent2 = pal["accent2"]
        fg = pal["fg_primary"]
        x, y = self.x, self.y
        cr.push_group()

        # Soft radial spotlight.
        glow_r = 72.0
        glow = cairo.RadialGradient(x, y, 4, x, y, glow_r)
        glow.add_color_stop_rgba(0.0, accent[0] / 255, accent[1] / 255, accent[2] / 255, 0.30)
        glow.add_color_stop_rgba(0.45, accent2[0] / 255, accent2[1] / 255, accent2[2] / 255, 0.12)
        glow.add_color_stop_rgba(1.0, accent2[0] / 255, accent2[1] / 255, accent2[2] / 255, 0.0)
        cr.set_source(glow)
        cr.arc(x, y, glow_r, 0, 2 * math.pi)
        cr.fill()

        # Expanding ripples.
        for k in range(2):
            phase = (elapsed * 0.62 + k * 0.5) % 1.0
            rr = 21.0 + phase * 30.0
            rgba(cr, accent, (1.0 - phase) * 0.34)
            cr.set_line_width(2.0)
            cr.arc(x, y, rr, 0, 2 * math.pi)
            cr.stroke()

        # Main ring.
        ring_r = 22.0 + 1.8 * math.sin(elapsed * 3.2) + 7.0 * (1.0 - ease_out_cubic(min(1.0, elapsed / 0.3)))
        rgba(cr, accent, 0.16)
        cr.set_line_width(8.0)
        cr.arc(x, y, ring_r, 0, 2 * math.pi)
        cr.stroke()
        rgba(cr, accent, 0.95)
        cr.set_line_width(2.6)
        cr.arc(x, y, ring_r, 0, 2 * math.pi)
        cr.stroke()
        rgba(cr, accent2, 0.85)
        cr.set_line_width(1.5)
        cr.arc(x, y, 7.0, 0, 2 * math.pi)
        cr.stroke()
        rgba(cr, accent, 1.0)
        cr.arc(x, y, 3.2, 0, 2 * math.pi)
        cr.fill()

        if self.label:
            layout = make_layout(cr, self.label, UI_FONT, 13.0, Pango.Weight.SEMIBOLD)
            tw, th = layout.get_pixel_size()
            pad_x, pad_y = 14.0, 8.0
            chip_w = tw + pad_x * 2
            chip_h = th + pad_y * 2
            chip_x = x + 34.0
            chip_y = y - chip_h - 18.0
            if chip_x + chip_w > width - 12:
                chip_x = x - 34.0 - chip_w
            if chip_x < 12:
                chip_x = 12
            if chip_y < 12:
                chip_y = y + 34.0
            if chip_y + chip_h > height - 12:
                chip_y = height - 12 - chip_h
            rounded_rect(cr, chip_x, chip_y, chip_w, chip_h, chip_h / 2.0)
            grad = cairo.LinearGradient(0, chip_y, 0, chip_y + chip_h)
            top = pal["card_top"]
            bottom = pal["card_bottom"]
            grad.add_color_stop_rgba(0.0, top[0] / 255, top[1] / 255, top[2] / 255, 0.96)
            grad.add_color_stop_rgba(1.0, bottom[0] / 255, bottom[1] / 255, bottom[2] / 255, 0.96)
            cr.set_source(grad)
            cr.fill_preserve()
            rgba(cr, accent, 0.55)
            cr.set_line_width(1.2)
            cr.stroke()
            rgba(cr, fg, 0.98)
            cr.move_to(chip_x + pad_x, chip_y + pad_y)
            PangoCairo.show_layout(cr, layout)

        cr.pop_group_to_source()
        cr.paint_with_alpha(alpha)


# --------------------------------------------------------------------------- #
# Main HUD
# --------------------------------------------------------------------------- #
class VoiceOverlay:
    def __init__(self, app, demo=False):
        self.app = app
        self.demo = demo
        self.state = "connecting"
        self.tool = ""
        self.user_text = ""
        self.gemini_text = ""
        # Animated reveal positions (in characters) and smooth tail scroll.
        self.user_anim = 0.0
        self.gemini_anim = 0.0
        self.user_vel = 0.0
        self.gemini_vel = 0.0
        self.gemini_scroll = 0.0
        self._dt = 1.0 / 60.0
        self.target_mic = 0.0
        self.target_out = 0.0
        self.mic = 0.0
        self.out = 0.0
        # Gated, slower-moving levels just for the dot-matrix artwork, so
        # background noise doesn't make the pill twitch.
        self.disp_mic = 0.0
        self.disp_out = 0.0
        self.last_level = time.monotonic()
        self.t = 0.0
        self.last_frame = 0
        self.reveal = 0.0
        self.leaving = False
        self.leave_started = 0.0
        self.paused = False
        self.spin_phase = 0.0
        self.ripple_phase = 0.0
        self.ridge_phase = 0.0
        self.bar_phase = 0.0
        self.wave_phase = 0.0
        self.dot_phase = 0.0
        self.work_phase = 0.0
        self.breath_phase = 0.0
        self.orb_hover = 0.0
        self.state_kind = "connecting"
        self._color_ready = False
        self.cur_color = (220.0, 220.0, 220.0)
        self._last_size = (0, 0)
        self._grain_buf, self.grain = self._make_grain()

        # Collapsed pill by default; click to unfold into the illustrated card.
        self.expanded_target = False
        self.expand = 0.0
        self.surface = None
        self.catcher = None
        self.catcher_area = None
        self.catcher_surface = None
        self.mouse = (0.0, 0.0)
        self.hover_orb = False
        self.hover_pause = False
        self.hover_stop = False

        self.config_path = overlay_config_path()
        self.config_mtime = self._config_mtime()
        self.theme_path = theme_colors_path()
        self.theme_mtime = self._theme_mtime()
        self._apply_config()

        self.window = Gtk.ApplicationWindow(application=app)
        self.window.set_decorated(False)
        self.window.set_resizable(False)
        self.window.set_title("Freedive Overlay")
        self.window.add_css_class("voice-overlay")
        css = Gtk.CssProvider()
        css.load_from_data(
            "window.voice-overlay, window.annotation-overlay, "
            "window.click-catcher-overlay { background: transparent; }"
        )
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )
        self.area = Gtk.DrawingArea()
        self.area.set_content_width(int(round(self.win_w)))
        self.area.set_content_height(int(round(self.win_h)))
        self.area.set_draw_func(self.draw)
        self.window.set_child(self.area)
        self.window.set_default_size(int(round(self.win_w)), int(round(self.win_h)))

        click = Gtk.GestureClick()
        click.set_button(1)
        click.connect("pressed", self.on_pressed)
        self.area.add_controller(click)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self.on_motion)
        motion.connect("leave", self.on_leave)
        self.area.add_controller(motion)

        self.setup_layer_shell()
        self.window.connect("realize", self.on_realize)
        self.area.add_tick_callback(self.tick)
        self.window.present()
        GLib.timeout_add(900, self.check_theme)
        if demo:
            GLib.timeout_add(150, self.run_demo)
        else:
            threading.Thread(target=self.read_stdin, daemon=True).start()

    def _make_grain(self):
        """Small tiled print-grain speckle pattern for the open art card."""
        rng = __import__("random").Random(1977)
        size = 144
        buf = bytearray(size * size * 4)
        for _ in range(2700):
            x = rng.randrange(size)
            y = rng.randrange(size)
            i = (y * size + x) * 4
            if rng.random() < 0.60:
                a = rng.randrange(3, 14)
                buf[i : i + 4] = bytes((a, a, a, a))
            else:
                a = rng.randrange(4, 14)
                buf[i : i + 4] = bytes((0, 0, 0, a))
        surface = cairo.ImageSurface.create_for_data(
            buf, cairo.FORMAT_ARGB32, size, size, size * 4
        )
        surface.mark_dirty()
        pattern = cairo.SurfacePattern(surface)
        pattern.set_extend(cairo.EXTEND_REPEAT)
        pattern.set_filter(cairo.FILTER_BILINEAR)
        return buf, pattern

    def _theme_mtime(self):
        try:
            return self.theme_path.stat().st_mtime_ns
        except OSError:
            return None

    def _config_mtime(self):
        try:
            return self.config_path.stat().st_mtime_ns
        except OSError:
            return None

    def _apply_config(self):
        cfg = load_overlay_config(self.config_path)
        self.overlay_cfg = cfg
        self.motion = float(cfg.get("motion", 1.0))
        self.card_w = float(cfg["width"])
        self.card_h = float(cfg["height"])
        self.mx = CARD_MARGIN_X
        self.my = CARD_MARGIN_TOP
        self.mb = CARD_MARGIN_BOTTOM
        self.win_w = self.card_w + 2.0 * self.mx
        self.win_h = self.card_h + self.my + self.mb
        self.card_radius = CARD_RADIUS
        self.sound_enabled = bool(cfg.get("sound", True)) and not SOUND_SILENT
        # Collapsed state is a compact, softly squared black "voice pill" with
        # a dot-matrix waveform. Clicking it unfolds into the art card.
        self.collapsed_h = max(23.0, min(32.0, self.card_h * 0.25))
        self.collapsed_w = self.collapsed_h * 3.35
        self.collapsed_radius = max(8.0, min(10.5, self.collapsed_h * 0.32))
        self.collapsed_center = (
            self.win_w / 2.0,
            self.my + self.card_h - self.collapsed_h / 2.0,
        )
        self.pause_center = (
            self.mx + self.card_w - PAUSE_FROM_RIGHT,
            self.my + CONTROL_TOP_REL,
        )
        self.stop_center = (
            self.mx + self.card_w - STOP_FROM_RIGHT,
            self.my + CONTROL_TOP_REL,
        )
        self.text_left = self.mx + TEXT_LEFT_REL
        # Keep the right side clear for the poster sun and the control stamps.
        self.art_reserve = max(82.0, self.card_h * 0.50)
        self.text_right = self.mx + self.card_w - self.art_reserve - 18.0
        self.card = (self.mx, self.my, self.card_w, self.card_h)
        self.palette = load_palette(self.theme_path, self.overlay_cfg)
        if not hasattr(self, "annotation"):
            self.annotation = AnnotationOverlay(self.app, lambda: self.palette)

    def _refresh_layout_live(self):
        old_size = (round(self.win_w, 2), round(self.win_h, 2))
        self._apply_config()
        new_size = (round(self.win_w, 2), round(self.win_h, 2))
        if new_size != old_size:
            w, h = int(round(self.win_w)), int(round(self.win_h))
            self.area.set_content_width(w)
            self.area.set_content_height(h)
            self.window.set_default_size(w, h)
            self.update_input_region()
        self.annotation.refresh()

    def check_theme(self):
        mtime = self._theme_mtime()
        cfg_mtime = self._config_mtime()
        if mtime != self.theme_mtime or cfg_mtime != self.config_mtime:
            self.theme_mtime = mtime
            self.config_mtime = cfg_mtime
            self._refresh_layout_live()
            self.area.queue_draw()
        return True

    # ------------------------------------------------------------------ #
    # Layer shell / input
    # ------------------------------------------------------------------ #
    def setup_layer_shell(self):
        try:
            Gtk4LayerShell.init_for_window(self.window)
            Gtk4LayerShell.set_namespace(self.window, "freedive-overlay")
            Gtk4LayerShell.set_layer(self.window, Gtk4LayerShell.Layer.OVERLAY)
            for edge in (
                Gtk4LayerShell.Edge.LEFT,
                Gtk4LayerShell.Edge.RIGHT,
                Gtk4LayerShell.Edge.TOP,
            ):
                Gtk4LayerShell.set_anchor(self.window, edge, False)
            Gtk4LayerShell.set_anchor(self.window, Gtk4LayerShell.Edge.BOTTOM, True)
            Gtk4LayerShell.set_margin(self.window, Gtk4LayerShell.Edge.BOTTOM, 22)
            Gtk4LayerShell.set_keyboard_mode(
                self.window, Gtk4LayerShell.KeyboardMode.NONE
            )
            Gtk4LayerShell.set_exclusive_zone(self.window, -1)
        except Exception as exc:  # pragma: no cover - compositor dependent
            print(f"overlay: layer shell unavailable: {exc}", file=sys.stderr)

    def on_realize(self, _window):
        self.surface = self.window.get_surface()
        self.update_input_region()

    def update_input_region(self):
        if self.surface is None:
            return
        if self.expanded_target:
            # Only the pause and stop stamps take pointer input; the art card
            # itself stays click-through, and an outside click collapses it.
            radius = 15.0
            bx, by = self.pause_center
            region = cairo.Region(
                cairo.RectangleInt(
                    int(bx - radius), int(by - radius),
                    int(radius * 2), int(radius * 2),
                )
            )
            bx, by = self.stop_center
            region.union(
                cairo.Region(
                    cairo.RectangleInt(
                        int(bx - radius), int(by - radius),
                        int(radius * 2), int(radius * 2),
                    )
                )
            )
        else:
            cx, cy = self.collapsed_center
            hw = self.collapsed_w / 2.0 + 4.0
            hh = self.collapsed_h / 2.0 + 4.0
            region = cairo.Region(
                cairo.RectangleInt(
                    int(cx - hw), int(cy - hh), int(hw * 2), int(hh * 2)
                )
            )
        with contextlib.suppress(Exception):
            self.surface.set_input_region(region)
        self.update_catcher_input_region()

    def ensure_catcher(self):
        """Full-monitor transparent layer that catches clicks outside the card."""
        if self.catcher is not None:
            return
        win = Gtk.ApplicationWindow(application=self.app)
        win.set_title("Freedive Outside Click")
        win.add_css_class("click-catcher-overlay")
        Gtk4LayerShell.init_for_window(win)
        Gtk4LayerShell.set_namespace(win, "freedive-catcher")
        # TOP sits below the card's OVERLAY layer but above normal windows.
        Gtk4LayerShell.set_layer(win, Gtk4LayerShell.Layer.TOP)
        for edge in (
            Gtk4LayerShell.Edge.LEFT,
            Gtk4LayerShell.Edge.RIGHT,
            Gtk4LayerShell.Edge.TOP,
            Gtk4LayerShell.Edge.BOTTOM,
        ):
            Gtk4LayerShell.set_anchor(win, edge, True)
            Gtk4LayerShell.set_margin(win, edge, 0)
        Gtk4LayerShell.set_keyboard_mode(win, Gtk4LayerShell.KeyboardMode.NONE)
        Gtk4LayerShell.set_exclusive_zone(win, -1)
        area = Gtk.DrawingArea()
        area.set_hexpand(True)
        area.set_vexpand(True)
        area.set_draw_func(lambda *_args: None)
        win.set_child(area)
        click = Gtk.GestureClick()
        click.set_button(1)
        click.connect("pressed", self.on_outside_pressed)
        area.add_controller(click)
        # As with the annotation layer, a tiny default size + all anchors makes
        # layer-shell stretch the catcher across the whole focused monitor.
        win.set_default_size(10, 10)
        win.connect("realize", self.on_catcher_realize)
        self.catcher = win
        self.catcher_area = area

    def on_catcher_realize(self, win):
        self.catcher_surface = win.get_surface()
        self.update_catcher_input_region()
        GLib.idle_add(lambda: (self.update_catcher_input_region(), False)[1])

    def update_catcher_input_region(self):
        surface = self.catcher_surface
        if surface is None or self.catcher is None:
            return
        try:
            display = self.catcher.get_display()
            monitor = display.get_monitor_at_surface(surface)
            geo = monitor.get_geometry()
            mw, mh = int(geo.width), int(geo.height)
        except Exception:
            return
        if mw <= 10 or mh <= 10:
            return
        region = cairo.Region(cairo.RectangleInt(0, 0, mw, mh))
        # Leave the art card itself out of the catcher's input region so it
        # stays click-through; every other pixel dismisses the card.
        card_x = (mw - self.win_w) / 2.0 + self.mx
        card_y = mh - 22.0 - self.win_h + self.my
        c0x = max(0, int(math.floor(card_x)))
        c0y = max(0, int(math.floor(card_y)))
        c1x = min(mw, int(math.ceil(card_x + self.card_w)))
        c1y = min(mh, int(math.ceil(card_y + self.card_h)))
        if c1x > c0x and c1y > c0y:
            region.subtract(
                cairo.Region(cairo.RectangleInt(c0x, c0y, c1x - c0x, c1y - c0y))
            )
        with contextlib.suppress(Exception):
            surface.set_input_region(region)

    def on_outside_pressed(self, _gesture, _n_press, x, y):
        if self.expanded_target and not self.leaving:
            dbg("outside click", round(x, 1), round(y, 1))
            self.set_expanded(False)
            chimes.play("close", self.sound_enabled)

    def set_expanded(self, expanded):
        if expanded == self.expanded_target:
            return
        self.expanded_target = expanded
        dbg("set_expanded", expanded)
        self.hover_orb = False
        self.hover_pause = False
        self.hover_stop = False
        if expanded:
            self.ensure_catcher()
            if self.catcher is not None:
                self.catcher.present()
        elif self.catcher is not None:
            self.catcher.set_visible(False)
        self.update_input_region()
        self.area.queue_draw()

    def in_collapsed_pill(self, x, y):
        cx, cy = self.collapsed_center
        return (
            abs(x - cx) <= self.collapsed_w / 2.0 + 4.0
            and abs(y - cy) <= self.collapsed_h / 2.0 + 4.0
        )

    def stop_hit(self, x, y):
        return math.hypot(x - self.stop_center[0], y - self.stop_center[1]) <= CONTROL_RADIUS + 1.5

    def pause_hit(self, x, y):
        return math.hypot(x - self.pause_center[0], y - self.pause_center[1]) <= CONTROL_RADIUS + 1.5

    def on_pressed(self, _gesture, _n_press, x, y):
        dbg("pressed", round(x, 1), round(y, 1), "expanded", self.expanded_target)
        if self.leaving:
            return
        if not self.expanded_target:
            if self.in_collapsed_pill(x, y):
                self.set_expanded(True)
                chimes.play("open", self.sound_enabled)
            return
        if self.stop_hit(x, y):
            self.stop_session()
            return
        if self.pause_hit(x, y):
            self.toggle_pause()
            return

    def stop_session(self):
        dbg("stop_session")
        chimes.play("close", self.sound_enabled)
        if self.demo:
            self.begin_close()
            return
        with contextlib.suppress(Exception):
            os.kill(os.getppid(), signal.SIGTERM)

    def toggle_pause(self):
        self.paused = not self.paused
        dbg("toggle_pause ->", self.paused)
        self.state = "paused" if self.paused else "listening"
        if self.paused:
            self.target_mic = 0.0
            self.target_out = 0.0
        self.area.queue_draw()
        if self.demo:
            chimes.play("pause" if self.paused else "resume", self.sound_enabled)
        if not self.demo:
            with contextlib.suppress(Exception):
                os.kill(os.getppid(), signal.SIGUSR1)

    def on_motion(self, _controller, x, y):
        self.mouse = (x, y)
        hover_orb = (
            self.in_collapsed_pill(x, y) if not self.expanded_target else False
        )
        hover_pause = self.expanded_target and self.pause_hit(x, y)
        hover_stop = self.expanded_target and self.stop_hit(x, y)
        if (
            hover_orb != self.hover_orb
            or hover_pause != self.hover_pause
            or hover_stop != self.hover_stop
        ):
            self.hover_orb = hover_orb
            self.hover_pause = hover_pause
            self.hover_stop = hover_stop
            self.area.queue_draw()
        pointer = "pointer" if (hover_orb or hover_pause or hover_stop) else "default"
        with contextlib.suppress(Exception):
            self.area.set_cursor_from_name(pointer)

    def on_leave(self, _controller):
        if self.hover_orb or self.hover_pause or self.hover_stop:
            self.hover_orb = False
            self.hover_pause = False
            self.hover_stop = False
            self.area.queue_draw()
        with contextlib.suppress(Exception):
            self.area.set_cursor_from_name("default")

    # ------------------------------------------------------------------ #
    # Input events
    # ------------------------------------------------------------------ #
    def read_stdin(self):
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except Exception:
                continue
            GLib.idle_add(self.apply_event, event)
        GLib.idle_add(self.begin_close)

    def apply_event(self, event):
        kind = event.get("type")
        if kind == "state":
            name = str(event.get("name", "listening"))
            dbg("event state", name, "tool", event.get("tool") or "")
            self.state = name
            self.paused = name == "paused"
            if self.paused:
                self.target_mic = 0.0
                self.target_out = 0.0
            self.tool = str(event.get("tool") or "")
        elif kind == "level":
            self.target_mic = float(event.get("mic") or 0.0)
            self.target_out = float(event.get("out") or 0.0)
            self.last_level = time.monotonic()
        elif kind == "transcript":
            new_user = str(event.get("user") or "").strip()
            new_gemini = str(event.get("gemini") or "").strip()
            if new_user != self.user_text:
                if not (
                    new_user.startswith(self.user_text)
                    or self.user_text.startswith(new_user)
                ):
                    self.user_anim = 0.0
                    self.user_vel = 0.0
                self.user_anim = min(self.user_anim, float(len(new_user)))
                self.user_text = new_user
            if new_gemini != self.gemini_text:
                if not (
                    new_gemini.startswith(self.gemini_text)
                    or self.gemini_text.startswith(new_gemini)
                ):
                    self.gemini_anim = 0.0
                    self.gemini_vel = 0.0
                    self.gemini_scroll = 0.0
                self.gemini_anim = min(self.gemini_anim, float(len(new_gemini)))
                self.gemini_text = new_gemini
                if not new_gemini:
                    self.gemini_scroll = 0.0
                    self.gemini_vel = 0.0
        elif kind == "annotation":
            self.annotation.show(event)
        elif kind == "expanded":
            self.set_expanded(bool(event.get("value")))
        return False

    def begin_close(self):
        if self.leaving:
            return False
        self.leaving = True
        self.leave_started = self.t
        return False

    # ------------------------------------------------------------------ #
    # Animation
    # ------------------------------------------------------------------ #
    def classify_state(self):
        if self.paused or self.state == "paused":
            return "paused"
        if self.state == "ended":
            return "ended"
        if self.state == "connecting":
            return "connecting"
        if self.state == "working":
            return "working"
        if self.out > 0.024:
            return "speaking"
        if self.mic > 0.048:
            return "hearing"
        if self.user_text and not self.gemini_text:
            return "working"  # thinking, waiting for the answer
        return "listening"

    def state_target_color(self, kind):
        pal = self.palette
        if kind == "hearing":
            return pal["cyan_hi"]
        if kind == "speaking":
            return pal["magenta"]
        if kind == "working":
            return pal["yellow"]
        if kind == "connecting":
            return pal["blue"]
        if kind in ("paused", "ended"):
            return mix(pal["fg_muted"], pal["bg"], 0.25)
        return pal["accent"]

    def tick(self, _area, clock):
        now = clock.get_frame_time()
        if self.last_frame:
            dt = min(0.05, max(0.0, (now - self.last_frame) / 1e6))
        else:
            dt = 1.0 / 60.0
        self.last_frame = now
        self._dt = dt
        self.t += dt
        if time.monotonic() - self.last_level > 0.35:
            self.target_mic = 0.0
            self.target_out = 0.0
        for attr, target in (("mic", self.target_mic), ("out", self.target_out)):
            cur = getattr(self, attr)
            # Gentle attack and a slower release so the orb never twitches.
            rate = 10.0 if target > cur else 5.5
            setattr(self, attr, cur + (target - cur) * (1.0 - math.exp(-dt * rate)))
        # Display levels: sensitive enough that a soft voice or Gemini's reply
        # visibly lights up both the pill and the poster, while idle room tone
        # stays calm.
        def _gate(v):
            g = max(0.0, (min(1.0, v) - 0.022) / 0.50)
            return min(1.0, (g ** 0.76) * 1.18)

        for attr, target, attack, release in (
            ("disp_mic", _gate(self.mic), 11.0, 3.4),
            ("disp_out", _gate(self.out), 9.5, 3.0),
        ):
            cur = getattr(self, attr)
            rate = attack if target > cur else release
            setattr(self, attr, cur + (target - cur) * (1.0 - math.exp(-dt * rate)))
        mic_e = min(1.0, self.disp_mic)
        out_e = min(1.0, self.disp_out)
        energy = max(mic_e, out_e)
        motion = self.motion
        self.breath_phase += dt * 1.05 * motion
        self.spin_phase += dt * (0.22 + 0.28 * energy) * motion
        self.ripple_phase += dt * (0.35 + 1.35 * energy) * motion
        self.ridge_phase += dt * (0.80 + 2.40 * energy) * motion
        self.bar_phase += dt * (2.2 + 4.2 * mic_e) * motion
        self.wave_phase += dt * (1.5 + 2.0 * out_e) * motion
        self.dot_phase += dt * (0.85 + 1.75 * energy) * motion
        self.work_phase += dt * (1.15 + 0.35 * energy) * motion
        # State-driven hue and design, blended smoothly so switching between
        # listening / hearing / speaking / working never flashes.
        self.state_kind = self.classify_state()
        target_color = self.state_target_color(self.state_kind)
        if not self._color_ready:
            self.cur_color = tuple(float(c) for c in target_color)
            self._color_ready = True
        else:
            k = 1.0 - math.exp(-dt * 5.5)
            self.cur_color = tuple(
                self.cur_color[i] + (target_color[i] - self.cur_color[i]) * k
                for i in range(3)
            )
        self.orb_hover += ((1.0 if self.hover_orb else 0.0) - self.orb_hover) * (
            1.0 - math.exp(-dt * 9.0)
        )
        # Smoothly stream transcript characters with eased velocity so chunks
        # never snap or race; the displayed reveal rate is continuous.
        for anim_attr, vel_attr, text, max_speed in (
            ("user_anim", "user_vel", self.user_text, 150.0),
            ("gemini_anim", "gemini_vel", self.gemini_text, 190.0),
        ):
            cur = getattr(self, anim_attr)
            vel = getattr(self, vel_attr)
            target = float(len(text))
            gap = target - cur
            if gap > 0.0:
                desired = min(max_speed, 46.0 + gap * 4.5)
                vel += (desired - vel) * (1.0 - math.exp(-dt * 11.0))
                step = vel * dt
                if step >= gap:
                    cur = target
                    vel *= 0.72
                else:
                    cur += step
            elif gap < 0.0:
                cur = target
                vel = 0.0
            else:
                vel += (0.0 - vel) * (1.0 - math.exp(-dt * 11.0))
                if vel < 0.5:
                    vel = 0.0
            setattr(self, anim_attr, cur)
            setattr(self, vel_attr, vel)
        target_expand = 1.0 if self.expanded_target else 0.0
        self.expand += (target_expand - self.expand) * (1.0 - math.exp(-dt * 13.0))
        if abs(target_expand - self.expand) < 0.002:
            self.expand = target_expand
        if self.leaving:
            self.reveal = max(0.0, self.reveal - dt / 0.22)
            if self.reveal <= 0.001:
                self.app.quit()
                return False
        else:
            self.reveal = min(1.0, self.reveal + dt / 0.30)
        self.area.queue_draw()
        return True

    # ------------------------------------------------------------------ #
    # Drawing
    # ------------------------------------------------------------------ #
    def draw_text(self, cr, layout, x, y, color, alpha=1.0):
        rgba(cr, color, alpha)
        cr.move_to(x, y)
        PangoCairo.show_layout(cr, layout)

    def draw(self, area, cr, width, height):
        if width != self._last_size[0] or height != self._last_size[1]:
            self._last_size = (width, height)
        reveal = ease_out_cubic(self.reveal)
        if reveal <= 0.001:
            return
        e = self.expand
        geom = self.card_geometry(e)
        pal = self.palette

        out_energy = min(1.0, self.disp_out)
        mic_energy = min(1.0, self.disp_mic)
        energy = max(out_energy, mic_energy)
        base = self.cur_color
        a1 = mix(base, (255, 255, 255), 0.06 + 0.10 * energy)
        a2 = mix(base, pal["bg"], 0.28 - 0.08 * energy)
        cr.push_group()
        self.paint_card(cr, geom, a1, a2, energy, mic_energy, out_energy)
        # Content clipped to the morphing shape.
        x, y, w, h, rad, px, py, pw, ph = geom
        cr.save()
        rounded_rect(cr, x, y, w, h, rad)
        cr.clip()
        # The voice pill dissolves into the art as the card opens; it only
        # belongs to the collapsed state.
        pill_alpha = 1.0 - smoothstep(0.08, 0.52, e)
        if pill_alpha > 0.001:
            cr.push_group()
            self.paint_voice_pill(
                cr, px, py, pw, ph, e, base, energy, out_energy, mic_energy
            )
            cr.pop_group_to_source()
            cr.paint_with_alpha(pill_alpha)
        text_alpha = max(0.0, min(1.0, (e - 0.42) / 0.45))
        if text_alpha > 0.0:
            cr.push_group()
            self.paint_text(cr, a1, a2, energy, geom)
            cr.pop_group_to_source()
            cr.paint_with_alpha(text_alpha)
        cr.restore()
        self.paint_rim(cr, geom, a1, a2, energy)
        cr.pop_group_to_source()
        cr.paint_with_alpha(reveal)

    def card_geometry(self, e):
        ex, ey, ew, eh = self.card
        cx, cy = self.collapsed_center
        cw, ch = self.collapsed_w, self.collapsed_h
        x = lerp(cx - cw / 2.0, ex, e)
        y = lerp(cy - ch / 2.0, ey, e)
        w = lerp(cw, ew, e)
        h = lerp(ch, eh, e)
        rad = lerp(self.collapsed_radius, self.card_radius, e)
        # The pill stays centered while it dissolves; it never travels into
        # the open card.
        px, py = cx, cy
        pw, ph = cw, ch
        return (x, y, w, h, rad, px, py, pw, ph)

    def _paint_ridge(
        self, cr, x, y, w, h, base, amp, freq, phase, drift,
        top_color, bottom_color, top_alpha, bottom_alpha,
        line_color=None, line_alpha=0.0, echoes=(),
    ):
        """One layered contour-wave ridge for the art card backdrop."""
        bottom = y + h + 3.0
        steps = 64

        def trace(closed):
            cr.new_path()
            first = True
            for i in range(steps + 1):
                u = i / steps
                px = x - 14.0 + (w + 28.0) * u
                py = (
                    y + h * base
                    + amp * math.sin(freq * 2.0 * math.pi * u + phase + drift)
                    + amp * 0.36 * math.sin(freq * 2.31 * 2.0 * math.pi * u - 0.6 * phase + drift * 1.37)
                    + amp * 0.15 * math.sin(freq * 4.20 * 2.0 * math.pi * u + 1.7 * phase - drift * 0.8)
                )
                if first:
                    cr.move_to(px, py)
                    first = False
                else:
                    cr.line_to(px, py)
            if closed:
                cr.line_to(x + w + 14.0, bottom)
                cr.line_to(x - 14.0, bottom)
                cr.close_path()

        trace(True)
        grad = cairo.LinearGradient(0.0, y + h * base - amp, 0.0, bottom)
        grad.add_color_stop_rgba(
            0.0, top_color[0] / 255.0, top_color[1] / 255.0, top_color[2] / 255.0, top_alpha
        )
        grad.add_color_stop_rgba(
            1.0, bottom_color[0] / 255.0, bottom_color[1] / 255.0, bottom_color[2] / 255.0, bottom_alpha
        )
        cr.set_source(grad)
        cr.fill()

        if line_color is None or line_alpha <= 0.0:
            return
        for dy, alpha_mul, line_w in ((0.0, 1.0, 1.05),) + tuple(echoes):
            cr.save()
            if dy:
                cr.translate(0.0, dy)
            trace(False)
            rgba(cr, line_color, line_alpha * alpha_mul)
            cr.set_line_width(line_w)
            cr.stroke()
            cr.restore()

    def paint_card(self, cr, geom, a1, a2, energy, mic_energy=0.0, out_energy=0.0):
        x, y, w, h, rad, px, py, pw, ph = geom
        e = smoothstep(0.0, 1.0, self.expand)
        pal = self.palette
        light = pal["is_light"]
        accent = pal["accent"]
        gold = pal["yellow"]
        magenta = pal["magenta"]
        cyan = pal["cyan"]
        cyan_hi = pal["cyan_hi"]
        voice = self.cur_color

        energy = max(0.0, min(1.0, float(energy)))
        # Lift soft levels so even quiet speech makes the print come alive.
        art_e = energy ** 0.60
        beat = 0.5 + 0.5 * math.sin(self.t * (2.8 + 2.6 * art_e))
        pulse = 0.35 + 0.65 * beat

        # Soft drop shadow under the floating surface (lighter on the pill).
        card_shadow = (0.17, 0.10, 0.055, 0.025) if light else (0.32, 0.20, 0.11, 0.055)
        pill_shadow = (0.22, 0.11, 0.05, 0.02)
        for i in range(4):
            alpha = lerp(pill_shadow[i], card_shadow[i], e)
            spread = i * (1.4 + 1.8 * e)
            drop = (2.5 + i * 3.6) * (0.45 + 0.55 * e)
            rounded_rect(
                cr, x - spread, y - spread * 0.35 + drop,
                w + spread * 2.0, h + spread * 2.0, rad + spread
            )
            rgba(cr, (0, 0, 0), alpha)
            cr.fill()

        # Body: deep black squarish pill at rest; as it opens it becomes a
        # rich little print with a sunset, contour waves, stars and grain.
        ink = mix(pal["bg_deep"], (6, 7, 15), 0.72 if light else 0.40)
        art_top = mix(ink, mix(accent, voice, 0.30 * art_e), 0.13 + 0.05 * art_e)
        art_mid = mix(ink, pal["bg"], 0.10)
        art_bot = mix(ink, mix(pal["bg"], accent, 0.22), 0.32)
        body_alpha = 0.94
        if pal.get("card_opacity") is not None:
            body_alpha = float(pal["card_opacity"])
        body_alpha = max(0.72, min(1.0, body_alpha))

        pill_top, pill_mid, pill_bot = (21, 21, 25), (11, 11, 15), (6, 6, 9)
        top = mix(pill_top, art_top, e)
        mid = mix(pill_mid, art_mid, e)
        bottom = mix(pill_bot, art_bot, e)
        alpha = lerp(0.975, body_alpha, e)
        grad = cairo.LinearGradient(0, y, 0, y + h)
        grad.add_color_stop_rgba(0.0, top[0] / 255, top[1] / 255, top[2] / 255, alpha)
        grad.add_color_stop_rgba(0.52, mid[0] / 255, mid[1] / 255, mid[2] / 255, alpha)
        grad.add_color_stop_rgba(1.0, bottom[0] / 255, bottom[1] / 255, bottom[2] / 255, min(1.0, alpha + 0.03))
        rounded_rect(cr, x, y, w, h, rad)
        cr.set_source(grad)
        cr.fill()

        if e <= 0.01:
            return

        cr.save()
        rounded_rect(cr, x, y, w, h, rad)
        cr.clip()

        # Warm wash from the top-left, tinted by whoever is speaking.
        wash_c = mix(accent, voice, 0.45 * art_e)
        wash = cairo.RadialGradient(
            x + w * 0.08, y + h * 0.06, 0.0,
            x + w * 0.08, y + h * 0.06, max(w * 0.55, h * 2.7),
        )
        wash.add_color_stop_rgba(
            0.0, wash_c[0] / 255, wash_c[1] / 255, wash_c[2] / 255,
            (0.20 + 0.16 * art_e) * e,
        )
        wash.add_color_stop_rgba(
            0.55, magenta[0] / 255, magenta[1] / 255, magenta[2] / 255,
            (0.055 + 0.07 * art_e) * e,
        )
        wash.add_color_stop_rgba(1.0, ink[0] / 255, ink[1] / 255, ink[2] / 255, 0.0)
        cr.set_source(wash)
        cr.rectangle(x, y, w, h)
        cr.fill()

        # ---- Poster sun on the right edge -------------------------------- #
        sun_x = x + w - h * 0.335
        sun_y = y + h * 0.40
        sun_r = h * 0.40 * (1.0 + 0.10 * art_e * (0.55 + 0.45 * pulse))

        halo_r = sun_r * (2.15 + 0.95 * art_e)
        halo = cairo.RadialGradient(sun_x, sun_y, sun_r * 0.30, sun_x, sun_y, halo_r)
        halo_c0 = mix(gold, (255, 252, 240), 0.20 + 0.20 * art_e)
        halo_c1 = mix(mix(accent, gold, 0.20), voice, 0.58 * art_e)
        halo.add_color_stop_rgba(
            0.0, halo_c0[0] / 255, halo_c0[1] / 255, halo_c0[2] / 255,
            (0.32 + 0.38 * art_e) * e,
        )
        halo.add_color_stop_rgba(
            0.46, halo_c1[0] / 255, halo_c1[1] / 255, halo_c1[2] / 255,
            (0.14 + 0.40 * art_e) * e,
        )
        halo.add_color_stop_rgba(
            1.0, voice[0] / 255, voice[1] / 255, voice[2] / 255, 0.0
        )
        cr.set_source(halo)
        cr.rectangle(x, y, w, h)
        cr.fill()

        sun = cairo.RadialGradient(
            sun_x - sun_r * 0.32, sun_y - sun_r * 0.38, sun_r * 0.06,
            sun_x, sun_y, sun_r * 1.12
        )
        sun_c0 = mix(mix(gold, (255, 250, 235), 0.38), (255, 253, 244), 0.34 * art_e * pulse)
        sun_c1 = mix(mix(gold, accent, 0.50), (255, 236, 214), 0.18 * art_e)
        sun_c2 = mix(mix(accent, magenta, 0.38), voice, 0.34 * art_e)
        sun.add_color_stop_rgba(0.0, sun_c0[0] / 255, sun_c0[1] / 255, sun_c0[2] / 255, 0.99 * e)
        sun.add_color_stop_rgba(0.40, sun_c1[0] / 255, sun_c1[1] / 255, sun_c1[2] / 255, 0.985 * e)
        sun.add_color_stop_rgba(0.78, sun_c2[0] / 255, sun_c2[1] / 255, sun_c2[2] / 255, 0.97 * e)
        sun.add_color_stop_rgba(1.0, magenta[0] / 255 * 0.72, magenta[1] / 255 * 0.62, magenta[2] / 255 * 0.66, 0.94 * e)
        cr.save()
        cr.arc(sun_x, sun_y, sun_r, 0.0, 2.0 * math.pi)
        cr.set_source(sun)
        cr.fill_preserve()
        cr.clip()
        # Retro sun-cut stripes growing thicker toward the horizon.
        for frac, thick in ((0.11, 0.014), (0.31, 0.022), (0.51, 0.033), (0.71, 0.046), (0.89, 0.060)):
            cr.rectangle(sun_x - sun_r - 2.0, sun_y + sun_r * frac, sun_r * 2.0 + 4.0, max(1.2, h * thick))
            rgba(cr, ink, 0.92)
            cr.fill()
        cr.restore()

        # Orbital ring slicing around the sun; it lifts and brightens with voice.
        ring_c = mix(mix(gold, (255, 250, 235), 0.30), voice, 0.45 * art_e)
        cr.save()
        cr.translate(sun_x, sun_y - h * 0.012)
        cr.rotate(-0.34)
        cr.scale(1.64, 0.45)
        cr.arc(0.0, 0.0, sun_r + 7.0 + 4.5 * art_e, 0.0, 2.0 * math.pi)
        rgba(cr, ring_c, (0.34 + 0.44 * art_e) * e)
        cr.set_line_width(1.25 + 0.55 * art_e)
        cr.stroke()
        cr.restore()

        # Ripple echoes bloom outward from the sun while either side talks.
        if art_e > 0.012:
            ripple_c = mix(voice, (255, 250, 240), 0.30)
            for k in range(3):
                phase = (self.ripple_phase * 0.62 + k / 3.0) % 1.0
                rr = sun_r * (1.12 + 1.32 * phase + 0.18 * art_e)
                fade = ((1.0 - phase) ** 1.7) * (0.05 + 0.58 * art_e) * e
                if fade <= 0.004:
                    continue
                cr.save()
                cr.translate(sun_x, sun_y - h * 0.012)
                cr.rotate(-0.34)
                cr.scale(1.64, 0.45)
                cr.arc(0.0, 0.0, rr, 0.0, 2.0 * math.pi)
                rgba(cr, ripple_c, fade)
                cr.set_line_width(0.8 + 1.3 * art_e)
                cr.stroke()
                cr.restore()

        # ---- Stars tucked around the edges ------------------------------- #
        warm_star = mix(gold, (255, 248, 235), 0.55)
        stars = (
            (0.030, 0.17, 0.72), (0.128, 0.11, 0.55), (0.148, 0.40, 0.62),
            (0.020, 0.62, 0.55), (0.075, 0.88, 0.70), (0.094, 0.25, 0.42),
            (0.742, 0.095, 0.55), (0.905, 0.085, 0.70), (0.622, 0.20, 0.45),
            (0.965, 0.58, 0.52), (0.845, 0.14, 0.48), (0.960, 0.25, 0.40),
        )
        for i, (u, v, size) in enumerate(stars):
            sx = x + w * u
            sy = y + h * v
            twinkle = 0.66 + 0.34 * math.sin(self.t * (0.9 + 2.8 * art_e) + i * 1.7)
            a = (0.28 + 0.30 * size) * twinkle * (0.85 + 0.72 * art_e) * e
            if art_e > 0.03:
                sg = cairo.RadialGradient(sx, sy, 0.0, sx, sy, 5.0 + 5.0 * art_e * size)
                sg.add_color_stop_rgba(
                    0.0, voice[0] / 255, voice[1] / 255, voice[2] / 255,
                    0.34 * art_e * e,
                )
                sg.add_color_stop_rgba(1.0, voice[0] / 255, voice[1] / 255, voice[2] / 255, 0.0)
                cr.set_source(sg)
                cr.arc(sx, sy, 5.0 + 5.0 * art_e * size, 0.0, 2.0 * math.pi)
                cr.fill()
            if size > 0.58:
                rgba(cr, warm_star, min(1.0, a) * 0.85)
                cr.set_line_width(0.75)
                arm = (2.2 + 2.2 * size) * (1.0 + 0.55 * art_e)
                cr.move_to(sx - arm, sy); cr.line_to(sx + arm, sy)
                cr.move_to(sx, sy - arm); cr.line_to(sx, sy + arm)
                cr.stroke()
            rgba(cr, warm_star, min(1.0, a))
            cr.arc(sx, sy, 0.55 + 0.85 * size, 0.0, 2.0 * math.pi)
            cr.fill()

        # ---- Horizon light behind the ridges ----------------------------- #
        hg = cairo.LinearGradient(0.0, y + h * 0.42, 0.0, y + h)
        hg.add_color_stop_rgba(0.0, voice[0] / 255, voice[1] / 255, voice[2] / 255, 0.0)
        hg.add_color_stop_rgba(
            0.45, voice[0] / 255, voice[1] / 255, voice[2] / 255,
            (0.10 + 0.40 * art_e) * e,
        )
        hg.add_color_stop_rgba(
            0.80, mix(voice, gold, 0.35)[0] / 255, mix(voice, gold, 0.35)[1] / 255,
            mix(voice, gold, 0.35)[2] / 255, (0.08 + 0.32 * art_e) * e,
        )
        hg.add_color_stop_rgba(1.0, accent[0] / 255, accent[1] / 255, accent[2] / 255, 0.0)
        cr.set_source(hg)
        cr.rectangle(x, y, w, h)
        cr.fill()

        # ---- Sunset contour-wave ridges ---------------------------------- #
        t = self.ridge_phase
        amp_mul = 1.0 + 1.35 * art_e
        line_mul = 1.0 + 1.15 * art_e

        def liven(c):
            return mix(c, (255, 250, 240), 0.11 * art_e)

        line_warm = mix(mix(gold, (255, 250, 235), 0.25), voice, 0.45 * art_e)
        line_cool = mix(mix(cyan_hi, (255, 255, 255), 0.22), voice, 0.45 * art_e)
        far_top = liven(mix(cyan_hi, ink, 0.50))
        far_bot = liven(mix(ink, cyan_hi, 0.16))
        mid_top = liven(mix(accent, gold, 0.26))
        mid_bot = liven(mix(ink, accent, 0.28))
        magenta_top = liven(mix(magenta, accent, 0.34))
        magenta_bot = liven(mix(ink, magenta, 0.20))
        teal_top = liven(mix(cyan, magenta, 0.12))
        teal_bot = liven(mix(ink, cyan, 0.18))

        self._paint_ridge(
            cr, x, y, w, h, 0.600, 5.0 * amp_mul, 0.92, 0.5, t * 0.20,
            far_top, far_bot, min(1.0, 0.46 + 0.12 * art_e) * e, 0.90 * e,
            line_color=line_cool, line_alpha=min(0.95, 0.32 * line_mul) * e,
        )
        self._paint_ridge(
            cr, x, y, w, h, 0.675, 7.0 * amp_mul, 0.76, 1.8, t * 0.26,
            mid_top, mid_bot, min(1.0, 0.58 + 0.12 * art_e) * e, 0.94 * e,
            line_color=line_warm, line_alpha=min(0.95, 0.52 * line_mul) * e,
            echoes=((3.2, 0.38, 0.85), (6.6, 0.16, 0.75)),
        )
        self._paint_ridge(
            cr, x, y, w, h, 0.765, 6.4 * amp_mul, 1.04, 3.0, t * 0.22,
            magenta_top, magenta_bot, min(1.0, 0.54 + 0.10 * art_e) * e, 0.95 * e,
            line_color=mix(line_warm, voice, 0.25), line_alpha=min(0.95, 0.34 * line_mul) * e,
            echoes=((3.0, 0.35, 0.8),),
        )
        self._paint_ridge(
            cr, x, y, w, h, 0.855, 5.0 * amp_mul, 0.90, 4.5, t * 0.29,
            teal_top, teal_bot, min(1.0, 0.68 + 0.08 * art_e) * e, 0.98 * e,
            line_color=line_cool, line_alpha=min(0.95, 0.28 * line_mul) * e,
            echoes=((2.8, 0.25, 0.75),),
        )
        self._paint_ridge(
            cr, x, y, w, h, 0.950, 3.6 * (1.0 + 0.75 * art_e), 1.24, 5.7, t * 0.32,
            mix(ink, (0, 0, 0), 0.10), mix(ink, (0, 0, 0), 0.35), 0.98 * e, 0.99 * e,
            line_color=line_warm, line_alpha=min(0.95, 0.22 * line_mul) * e,
        )

        # ---- Ink wash behind the transcript so text stays crisp ---------- #
        reserve = max(82.0, self.card_h * 0.50)
        clear_a = max(0.30, min(0.86, (w - reserve - 20.0) / w))
        clear_b = min(0.97, clear_a + 0.10)
        scrim = cairo.LinearGradient(x, 0.0, x + w, 0.0)
        scrim.add_color_stop_rgba(0.0, ink[0] / 255, ink[1] / 255, ink[2] / 255, 0.50 * e)
        scrim.add_color_stop_rgba(0.05, ink[0] / 255, ink[1] / 255, ink[2] / 255, 0.56 * e)
        scrim.add_color_stop_rgba(clear_a, ink[0] / 255, ink[1] / 255, ink[2] / 255, 0.48 * e)
        scrim.add_color_stop_rgba(clear_b, ink[0] / 255, ink[1] / 255, ink[2] / 255, 0.02 * e)
        scrim.add_color_stop_rgba(1.0, ink[0] / 255, ink[1] / 255, ink[2] / 255, 0.0)
        cr.set_source(scrim)
        cr.rectangle(x, y, w, h)
        cr.fill()

        # Print grain over everything.
        cr.save()
        cr.set_source(self.grain)
        cr.paint_with_alpha(min(1.0, 0.92 * e))
        cr.restore()

        cr.restore()

    def paint_rim(self, cr, geom, a1, a2, energy):
        x, y, w, h, rad = geom[:5]
        e = smoothstep(0.0, 1.0, self.expand)
        pal = self.palette
        hover = self.orb_hover
        accent = pal["accent"]
        gold = pal["yellow"]

        # Crisp print edge: a warm rim fading into the accent at bottom-right.
        rim = cairo.LinearGradient(x, y, x + w * 0.88, y + h)
        rim.add_color_stop_rgba(
            0.0, 1.0, 240 / 255.0, 222 / 255.0,
            lerp(0.20 + 0.10 * hover, 0.62 + 0.10 * hover, e),
        )
        rim.add_color_stop_rgba(0.26, 1.0, 0.93, 0.86, lerp(0.10, 0.22, e))
        rim.add_color_stop_rgba(0.58, 1.0, 0.92, 0.85, 0.075)
        rim.add_color_stop_rgba(0.82, gold[0] / 255, gold[1] / 255, gold[2] / 255, lerp(0.05, 0.28, e))
        rim.add_color_stop_rgba(
            1.0, accent[0] / 255, accent[1] / 255, accent[2] / 255,
            lerp(0.06, 0.48 + 0.14 * hover, e),
        )
        rounded_rect(cr, x + 0.5, y + 0.5, w - 1.0, h - 1.0, max(1.0, rad - 0.5))
        cr.set_source(rim)
        cr.set_line_width(1.2)
        cr.stroke()

        # Fine inner print-frame hairline once open.
        if e > 0.03:
            inset = 4.5
            frame = cairo.LinearGradient(x, y, x + w, y + h)
            frame.add_color_stop_rgba(0.0, 1.0, 0.91, 0.80, 0.24 * e)
            frame.add_color_stop_rgba(0.45, 1.0, 0.90, 0.80, 0.06 * e)
            frame.add_color_stop_rgba(1.0, accent[0] / 255, accent[1] / 255, accent[2] / 255, 0.16 * e)
            rounded_rect(
                cr, x + inset, y + inset, w - 2.0 * inset, h - 2.0 * inset,
                max(1.0, rad - inset),
            )
            cr.set_source(frame)
            cr.set_line_width(0.8)
            cr.stroke()

    def paint_voice_pill(self, cr, cx, cy, w, h, e, base, energy, out_energy, mic_energy):
        """Softly squared black voice pill with a dot-matrix waveform."""
        rad = self.collapsed_radius
        bg_alpha = smoothstep(0.02, 0.38, e)
        hover = self.orb_hover

        # Black capsule body appears under the waveform as the card opens;
        # when collapsed the outer surface is already this black pill.
        if bg_alpha > 0.001:
            # soft contact shadow under the voice pill
            rgba(cr, (0, 0, 0), 0.42 * bg_alpha)
            rounded_rect(
                cr, cx - w / 2.0 + 1.0, cy - h / 2.0 + 2.2,
                w - 2.0, h, rad
            )
            cr.fill()

            body = cairo.LinearGradient(0, cy - h / 2.0, 0, cy + h / 2.0)
            body.add_color_stop_rgba(0.0, 0.092 + 0.02 * hover, 0.092 + 0.02 * hover, 0.104 + 0.02 * hover, 0.98 * bg_alpha)
            body.add_color_stop_rgba(0.55, 0.040, 0.040, 0.048, 0.98 * bg_alpha)
            body.add_color_stop_rgba(1.0, 0.024, 0.024, 0.028, 0.98 * bg_alpha)
            rounded_rect(cr, cx - w / 2.0, cy - h / 2.0, w, h, rad)
            cr.set_source(body)
            cr.fill()

            cr.save()
            rounded_rect(cr, cx - w / 2.0, cy - h / 2.0, w, h, rad)
            cr.clip()
            sheen = cairo.LinearGradient(0, cy - h / 2.0, 0, cy + h * 0.12)
            sheen.add_color_stop_rgba(0.0, 1, 1, 1, (0.11 + 0.04 * hover) * bg_alpha)
            sheen.add_color_stop_rgba(1.0, 1, 1, 1, 0.0)
            cr.set_source(sheen)
            cr.rectangle(cx - w / 2.0, cy - h / 2.0, w, h * 0.62)
            cr.fill()
            # inner hairline
            rounded_rect(
                cr, cx - w / 2.0 + 1.8, cy - h / 2.0 + 1.8,
                w - 3.6, h - 3.6, max(1.0, rad - 1.8)
            )
            cr.set_source_rgba(1, 1, 1, 0.055 * bg_alpha)
            cr.set_line_width(0.8)
            cr.stroke()
            cr.restore()

            rim = cairo.LinearGradient(0, cy - h / 2.0, 0, cy + h / 2.0)
            rim.add_color_stop_rgba(0.0, 1, 1, 1, (0.24 + 0.12 * hover) * bg_alpha)
            rim.add_color_stop_rgba(0.45, 1, 1, 1, 0.075 * bg_alpha)
            rim.add_color_stop_rgba(1.0, 1, 1, 1, 0.055 * bg_alpha)
            rounded_rect(
                cr, cx - w / 2.0 + 0.5, cy - h / 2.0 + 0.5,
                w - 1.0, h - 1.0, max(1.0, rad - 0.5)
            )
            cr.set_source(rim)
            cr.set_line_width(1.0)
            cr.stroke()

            # thin highlight along the top lip
            cr.save()
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.set_line_width(1.0)
            lip_y = cy - h / 2.0 + 1.1
            lip_l = cx - w / 2.0 + rad + 2.0
            lip_r = cx + w / 2.0 - rad - 2.0
            lip = cairo.LinearGradient(lip_l, 0.0, lip_r, 0.0)
            lip.add_color_stop_rgba(0.0, 1, 1, 1, 0.44 * bg_alpha)
            lip.add_color_stop_rgba(0.55, 1, 1, 1, 0.13 * bg_alpha)
            lip.add_color_stop_rgba(1.0, 1, 1, 1, 0.0)
            cr.set_source(lip)
            cr.move_to(lip_l, lip_y)
            cr.line_to(lip_r, lip_y)
            cr.stroke()
            cr.restore()

        cr.save()
        rounded_rect(cr, cx - w / 2.0, cy - h / 2.0, w, h, rad)
        cr.clip()
        self._draw_dot_grid(
            cr, cx, cy, w, h, 19, 9, 6.5, 2.8, 0.82,
            1.0, base, out_energy, mic_energy,
        )
        cr.restore()

    def _draw_dot_grid(
        self, cr, cx, cy, w, h, cols, rows, inset_x, inset_y, dot_r,
        layer_alpha, base, out_e, mic_e,
    ):
        kind = self.state_kind
        tint = mix((244, 243, 238), base, 0.15)
        grid_w = w - 2.0 * inset_x
        grid_h = h - 2.0 * inset_y
        step_x = grid_w / (cols - 1.0)
        step_y = grid_h / (rows - 1.0)
        x0 = cx - grid_w / 2.0
        y0 = cy - grid_h / 2.0

        voice_kind = kind in ("listening", "hearing", "speaking")
        if kind == "hearing":
            level = min(1.0, max(0.10, mic_e * 1.12))
        elif kind == "speaking":
            level = min(1.0, max(0.10, out_e * 1.12))
        else:
            level = 0.0

        phase = self.dot_phase
        work = self.work_phase * (1.05 if kind == "working" else 0.75)
        center_row = (rows - 1) / 2.0
        center_col = (cols - 1) / 2.0

        # Soft ambient glow behind the waveform.
        if voice_kind and layer_alpha > 0.01:
            cr.save()
            cr.translate(cx, cy)
            cr.scale(w * 0.46, max(4.5, h * 0.42))
            glow = cairo.RadialGradient(0, 0, 0, 0, 0, 1.0)
            if kind == "listening":
                ga = 0.035 * layer_alpha
            else:
                ga = (0.055 + 0.065 * level) * layer_alpha
            glow.add_color_stop_rgba(0.0, tint[0] / 255, tint[1] / 255, tint[2] / 255, ga)
            glow.add_color_stop_rgba(1.0, tint[0] / 255, tint[1] / 255, tint[2] / 255, 0.0)
            cr.set_source(glow)
            cr.arc(0, 0, 1.0, 0, 2 * math.pi)
            cr.fill()
            cr.restore()

        amps = [0.0] * cols
        if voice_kind:
            for ci in range(cols):
                c = (ci / (cols - 1.0)) * 2.0 - 1.0
                if kind == "listening":
                    # Calm, slow ripple; ignores low-level mic noise entirely.
                    env = 0.5 + 0.5 * math.sin(
                        phase * 0.55 + ci * 0.31
                        + 0.6 * math.sin(phase * 0.33 + ci * 0.11)
                    )
                else:
                    s1 = 0.5 + 0.5 * math.sin(
                        phase * 0.95 + ci * 0.46
                        + 0.75 * math.sin(phase * 0.42 + ci * 0.17)
                    )
                    s2 = 0.5 + 0.5 * math.sin(phase * 0.58 - ci * 0.23 + 1.3)
                    env = (0.62 * s1 + 0.38 * s2) ** 2.0
                env *= 0.72 + 0.28 * (1.0 - abs(c) ** 1.7)
                amps[ci] = env

        for ri in range(rows):
            dy = ri - center_row
            for ci in range(cols):
                x = x0 + ci * step_x
                y = y0 + ri * step_y
                active = 0.0
                if voice_kind:
                    env = amps[ci]
                    if kind == "listening":
                        sigma = 0.45 + 0.35 * env
                        peak = 0.09 + 0.26 * env
                        active = peak * math.exp(-(dy * dy) / (2.0 * sigma * sigma))
                    else:
                        lvl = max(0.0, min(1.0, level))
                        sigma = (
                            0.52
                            + (0.95 + 0.95 * lvl) * (0.20 + 0.80 * env)
                            * (0.42 + 0.58 * lvl)
                            + 0.27 * lvl
                        )
                        peak = 0.22 + 0.84 * (0.25 + 0.75 * env) * (0.40 + 0.60 * lvl)
                        active = peak * math.exp(-(dy * dy) / (2.0 * sigma * sigma))
                        active *= 0.90 + 0.10 * math.sin(phase * 1.4 + ci * 0.70)
                    active = max(0.0, min(0.95, active))
                elif kind in ("working", "connecting"):
                    # Three quiet sequential dots along the center row.
                    if abs(dy) < 0.01:
                        for k, off in enumerate((-2, 0, 2)):
                            if ci == int(round(center_col)) + off:
                                pulse = 0.5 + 0.5 * math.sin(work - k * 1.15)
                                active = 0.10 + 0.62 * (pulse ** 2)

                a = min(1.0, (0.048 + active * 0.92) * layer_alpha)
                if a <= 0.006:
                    continue
                if active > 0.06:
                    rgba(cr, tint, min(0.5, active * 0.28) * layer_alpha)
                    cr.arc(x, y, dot_r * 2.15, 0, 2 * math.pi)
                    cr.fill()
                    rgba(cr, mix(tint, (255, 255, 255), 0.32), a)
                else:
                    rgba(cr, (235, 235, 235), a)
                cr.arc(x, y, dot_r, 0, 2 * math.pi)
                cr.fill()

        if kind == "paused":
            bar_w = max(1.7, dot_r * 1.9)
            bar_h = h * 0.34
            gap = bar_w * 1.15
            rgba(cr, (238, 238, 238), 0.82 * layer_alpha)
            rounded_rect(
                cr, cx - gap / 2.0 - bar_w, cy - bar_h / 2.0,
                bar_w, bar_h, bar_w / 2.0
            )
            cr.fill()
            rounded_rect(
                cr, cx + gap / 2.0, cy - bar_h / 2.0,
                bar_w, bar_h, bar_w / 2.0
            )
            cr.fill()

    def paint_text(self, cr, a1, a2, energy, geom):
        pal = self.palette
        accent = pal["accent"]
        gold = pal["yellow"]
        # Warm gallery-white inks work over the poster art.
        fg = (255, 247, 236)
        fg_soft = (243, 232, 221)
        fg_muted = (218, 207, 203)
        paper_ink = mix(pal["bg_deep"], (6, 7, 15), 0.45)
        kind = self.state_kind
        text_x = self.text_left
        right = self.text_right
        text_w = right - text_x
        card_x, card_y, card_w, card_h = self.card

        # Small squared ink stamps for pause/play and stop.
        def draw_control_button(center, hovered):
            cx, cy = center
            size = CONTROL_RADIUS * 2.0
            cr.save()
            cr.translate(cx - CONTROL_RADIUS, cy - CONTROL_RADIUS)
            if hovered:
                glow = cairo.RadialGradient(CONTROL_RADIUS, CONTROL_RADIUS, 4.0, CONTROL_RADIUS, CONTROL_RADIUS, CONTROL_RADIUS * 2.2)
                glow.add_color_stop_rgba(0.0, gold[0] / 255, gold[1] / 255, gold[2] / 255, 0.26)
                glow.add_color_stop_rgba(1.0, gold[0] / 255, gold[1] / 255, gold[2] / 255, 0.0)
                cr.set_source(glow)
                cr.arc(CONTROL_RADIUS, CONTROL_RADIUS, CONTROL_RADIUS * 2.2, 0.0, 2.0 * math.pi)
                cr.fill()
            rounded_rect(cr, 0.0, 0.0, size, size, 7.0)
            if hovered:
                fill = cairo.LinearGradient(0.0, 0.0, 0.0, size)
                fill.add_color_stop_rgba(0.0, gold[0] / 255, gold[1] / 255, gold[2] / 255, 0.98)
                fill.add_color_stop_rgba(1.0, accent[0] / 255, accent[1] / 255, accent[2] / 255, 0.96)
            else:
                fill = cairo.LinearGradient(0.0, 0.0, 0.0, size)
                fill.add_color_stop_rgba(0.0, paper_ink[0] / 255, paper_ink[1] / 255, paper_ink[2] / 255, 0.80)
                fill.add_color_stop_rgba(1.0, 4 / 255.0, 4 / 255.0, 9 / 255.0, 0.88)
            cr.set_source(fill)
            cr.fill()
            rounded_rect(cr, 0.5, 0.5, size - 1.0, size - 1.0, 6.5)
            if hovered:
                rgba(cr, (255, 250, 240), 0.85)
            else:
                rim_g = cairo.LinearGradient(0.0, 0.0, size, size)
                rim_g.add_color_stop_rgba(0.0, 1.0, 0.93, 0.85, 0.68)
                rim_g.add_color_stop_rgba(0.55, 1.0, 0.90, 0.82, 0.18)
                rim_g.add_color_stop_rgba(1.0, accent[0] / 255, accent[1] / 255, accent[2] / 255, 0.58)
                cr.set_source(rim_g)
            cr.set_line_width(1.0)
            cr.stroke()
            # tiny top highlight
            lip = cairo.LinearGradient(7.0, 0.0, size - 7.0, 0.0)
            lip.add_color_stop_rgba(0.0, 1, 1, 1, 0.0)
            lip.add_color_stop_rgba(0.35, 1, 1, 1, 0.38 if not hovered else 0.75)
            lip.add_color_stop_rgba(1.0, 1, 1, 1, 0.0)
            cr.set_source(lip)
            cr.set_line_width(0.9)
            cr.move_to(7.0, 1.25)
            cr.line_to(size - 7.0, 1.25)
            cr.stroke()
            cr.restore()
            if hovered:
                return paper_ink
            return fg_soft

        pause_color = draw_control_button(self.pause_center, self.hover_pause)
        px, py = self.pause_center
        rgba(cr, pause_color, 0.97)
        if self.paused:
            cr.move_to(px - 2.2, py - 4.2)
            cr.line_to(px + 4.0, py)
            cr.line_to(px - 2.2, py + 4.2)
            cr.close_path()
            cr.fill()
        else:
            rounded_rect(cr, px - 3.4, py - 4.3, 2.2, 8.6, 1.0)
            cr.fill()
            rounded_rect(cr, px + 1.2, py - 4.3, 2.2, 8.6, 1.0)
            cr.fill()

        stop_color = draw_control_button(self.stop_center, self.hover_stop)
        sx, sy = self.stop_center
        rounded_rect(cr, sx - 3.4, sy - 3.4, 6.8, 6.8, 1.7)
        rgba(cr, stop_color, 0.97)
        cr.fill()

        # User line: compact, single-line, on the same row as the controls.
        uy = card_y + USER_TOP_REL
        user_x = text_x + 30.0
        user_right = self.pause_center[0] - CONTROL_RADIUS - 11.0
        user_w = max(60.0, user_right - user_x)
        if self.user_text:
            prefix = make_layout(cr, "You", UI_FONT, 12.0, Pango.Weight.SEMIBOLD)
            self.draw_text(cr, prefix, text_x, uy + 0.5, mix(gold, (255, 246, 235), 0.35), 0.96)
            u_text = self.user_text[: int(self.user_anim)]
            if u_text:
                u_layout = make_layout(
                    cr, u_text, UI_FONT, 12.0, Pango.Weight.NORMAL, width=user_w, wrap=False
                )
                self.draw_text(cr, u_layout, user_x, uy + 0.5, fg_soft, 0.95)
            divider = cairo.LinearGradient(text_x, 0.0, text_x + user_w + 30.0, 0.0)
            divider.add_color_stop_rgba(0.0, gold[0] / 255, gold[1] / 255, gold[2] / 255, 0.34)
            divider.add_color_stop_rgba(0.45, accent[0] / 255, accent[1] / 255, accent[2] / 255, 0.20)
            divider.add_color_stop_rgba(1.0, accent[0] / 255, accent[1] / 255, accent[2] / 255, 0.0)
            cr.set_source(divider)
            cr.rectangle(text_x, card_y + 35.5, user_w + 30.0, 1.0)
            cr.fill()

        gy = card_y + GEMINI_TOP_REL
        if self.gemini_text:
            full = self.gemini_text
            g_layout = make_layout(
                cr, full, UI_FONT, 15.5, Pango.Weight.MEDIUM, width=text_w, wrap=True
            )
            total_h = float(g_layout.get_pixel_size()[1])
            line_h = 20.0
            if g_layout.get_line_count() > 0:
                ext = g_layout.get_line(0).get_pixel_extents()[1]
                line_h = float(ext.height) or 20.0
            avail_h = max(line_h, card_h - GEMINI_TOP_REL - 10.0)
            visible_lines = max(1, int(avail_h // line_h))
            visible_h = visible_lines * line_h

            idx = max(0, min(len(full), int(self.gemini_anim)))
            if idx < len(full):
                byte_idx = len(full[:idx].encode("utf-8"))
                pos = g_layout.index_to_pos(byte_idx)
                caret_x = pos.x / Pango.SCALE
                caret_y = pos.y / Pango.SCALE
                caret_h = (pos.height / Pango.SCALE) or line_h
                revealed_bottom = min(total_h, max(0.0, caret_y + caret_h))
            else:
                caret_x = caret_y = caret_h = 0.0
                revealed_bottom = total_h
            target_scroll = max(0.0, revealed_bottom - visible_h)
            dt = self._dt
            # Glide smoothly toward the target scroll; never snap mid-answer.
            self.gemini_scroll += (target_scroll - self.gemini_scroll) * (
                1.0 - math.exp(-dt * 8.5)
            )
            if abs(target_scroll - self.gemini_scroll) < 0.08:
                self.gemini_scroll = target_scroll

            if idx > 0:
                cr.save()
                cr.rectangle(text_x - 2.0, gy - 1.0, text_w + 4.0, visible_h + 1.0)
                cr.clip()
                top_y = gy - self.gemini_scroll
                if idx < len(full):
                    # Reveal the stable full layout up to the animated caret so
                    # line wrapping never reflows while text streams in.
                    cr.save()
                    if caret_y > 0.5:
                        cr.rectangle(text_x - 2.0, top_y, text_w + 4.0, caret_y + 0.5)
                    if caret_x > 0.2:
                        cr.rectangle(text_x, top_y + caret_y, caret_x + 0.8, caret_h + 1.5)
                    cr.clip()
                    self.draw_text(cr, g_layout, text_x + 0.7, top_y + 1.1, (4, 5, 11), 0.46)
                    self.draw_text(cr, g_layout, text_x, top_y, fg, 0.99)
                    cr.restore()
                else:
                    self.draw_text(cr, g_layout, text_x + 0.7, top_y + 1.1, (4, 5, 11), 0.46)
                    self.draw_text(cr, g_layout, text_x, top_y, fg, 0.99)
                cr.restore()
        elif kind != "ended":
            if kind == "paused":
                placeholder = "Paused  ·  press play to resume"
            elif kind == "connecting":
                placeholder = "Connecting to Gemini…"
            elif self.state == "working":
                label = f" · {self.tool.replace('_', ' ')}" if self.tool else ""
                placeholder = f"Working{label}…"
            elif kind == "working":
                dots = "." * (1 + int((self.t * 2.5) % 3.0))
                placeholder = f"Thinking{dots}"
            else:
                placeholder = "Listening…"
            p_layout = make_layout(cr, placeholder, UI_FONT, 14.5, Pango.Weight.NORMAL)
            self.draw_text(cr, p_layout, text_x + 0.6, gy + 1.6, (4, 5, 11), 0.40)
            self.draw_text(cr, p_layout, text_x, gy + 1.0, fg_muted, 0.90)

    # ------------------------------------------------------------------ #
    # Standalone demo (used for visual testing and screenshots)
    # ------------------------------------------------------------------ #
    def run_demo(self):
        script = [
            (0.15, {"type": "state", "name": "connecting"}),
            (0.95, {"type": "state", "name": "listening"}),
            (1.55, {"type": "auto_expand", "value": True}),
            (1.90, {"type": "transcript", "user": "How much flour does the recipe need?", "gemini": ""}),
            (
                2.50,
                {
                    "type": "transcript",
                    "user": "How much flour does the recipe need?",
                    "gemini": "It needs about 500 grams of flour, plus a little extra for dusting.",
                },
            ),
            (3.20, {"type": "annotation", "x": 620, "y": 330, "label": "Save button"}),
            (5.20, {"type": "state", "name": "working", "tool": "screenshot"}),
            (
                5.80,
                {
                    "type": "transcript",
                    "user": "Point to the save button on my screen.",
                    "gemini": "Opening the screenshot now and locating the save button.",
                },
            ),
        ]

        def handle(event):
            if event.get("type") == "auto_expand":
                self.set_expanded(bool(event.get("value")))
                return False
            return self.apply_event(event)

        GLib.timeout_add(150, lambda: (handle(script[0][1]), False)[1])
        for when, event in script[1:]:
            GLib.timeout_add(
                int(150 + when * 1000),
                lambda e=event: (handle(e), False)[1],
            )

        def levels():
            t = self.t
            if 0.9 < t < 2.1:
                mic = max(0.0, 0.35 + 0.35 * math.sin(t * 13.0) + 0.15 * math.sin(t * 31.0))
                out = 0.0
            elif 2.2 < t < 4.9:
                mic = 0.02
                out = max(0.0, 0.55 + 0.3 * math.sin(t * 11.0) + 0.15 * math.sin(t * 27.0))
            elif 5.0 < t < 7.5:
                mic = 0.05
                out = 0.35
            else:
                mic = 0.04 + 0.04 * math.sin(t * 2.0)
                out = 0.0
            self.apply_event(
                {
                    "type": "level",
                    "mic": 0.0 if t < 0.75 or t > 7.2 else mic,
                    "out": 0.0 if t < 1.9 or t > 7.0 else out,
                }
            )
            return True

        GLib.timeout_add(50, levels)
        return False


def main(argv):
    demo = "--demo" in argv
    app = Gtk.Application(
        application_id="io.github.freedive.overlay",
        flags=Gio.ApplicationFlags.NON_UNIQUE,
    )

    def on_activate(application):
        VoiceOverlay(application, demo=demo)

    app.connect("activate", on_activate)
    return app.run([sys.argv[0]])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
