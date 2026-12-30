#!/usr/bin/env python3
"""Floating voice HUD for Freedive (GTK4 + gtk4-layer-shell + Cairo).

The Freedive session process launches this on the Wayland desktop and feeds
it newline-delimited JSON on stdin:

  {"type":"state","name":"connecting|listening|working|ended","tool":"..."}
  {"type":"level","mic":0.0,"out":0.0}
  {"type":"transcript","user":"...","gemini":"...","turns":[["You","..."],["Gemini","..."]]}
  {"type":"history","items":[{"id":"...","title":"...","preview":"...","turns":[["You","..."]]}]}
  {"type":"annotation","x":400,"y":300,"label":"Save button"}
  {"type":"full","value":true}

The overlay writes two kinds of JSON lines back on stdout for the parent:
  {"type":"send","text":"typed question"}
  {"type":"history_request"}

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
  * The card's expand stamp opens a compact mobile-style chat panel: a quiet
    top bar with a breadcrumb that opens saved conversation history, soft
    right-aligned user bubbles, plain assistant text, and a rounded composer
    that accepts typed questions as well as voice. The panel owns the
    keyboard while open; Escape or a click outside returns to the card.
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
FULL_FROM_RIGHT = 93.0

SCROLLBAR_W = 4.0
SCROLLBAR_HIT_W = 14.0
SCROLLBAR_MARGIN_RIGHT = 8.0
SCROLLBAR_MIN_THUMB = 20.0

FULL_PANEL_MAX_W = 432.0
FULL_PANEL_MAX_H = 760.0
FULL_PANEL_MARGIN = 24.0
FULL_PANEL_RADIUS = 34.0
FULL_TOPBAR_H = 62.0
FULL_COMPOSER_MIN_H = 52.0
FULL_COMPOSER_MAX_H = 116.0
FULL_SCROLLBAR_W = 4.0
FULL_SCROLLBAR_HIT_W = 22.0
FULL_SCROLLBAR_MIN_THUMB = 36.0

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


def grad_stop(grad, stop, color, alpha=1.0):
    grad.add_color_stop_rgba(
        stop, color[0] / 255.0, color[1] / 255.0, color[2] / 255.0, alpha
    )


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


def overlay_monitor_override():
    """Optional XDG connector name used to pin the HUD to one output."""
    wanted = os.environ.get("FREEDIVE_OVERLAY_MONITOR", "").strip()
    if not wanted:
        return None
    display = Gdk.Display.get_default()
    if display is None:
        return None
    monitors = display.get_monitors()
    for index in range(monitors.get_n_items()):
        monitor = monitors.get_item(index)
        connector = ""
        if hasattr(monitor, "get_connector"):
            connector = monitor.get_connector() or ""
        if wanted in (connector, monitor.get_model()):
            return monitor
    return None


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
        self.gemini_scroll_max = 0.0
        self.gemini_scroll_user = False
        self.scroll_dragging = False
        self.scroll_drag_offset = 0.0
        self.scroll_track_rect = None  # (x, y, w, h) in window coords
        self.scroll_thumb_rect = None  # (x, y, w, h) in window coords
        self.hover_scrollbar = False
        self.gemini_view_rect = None  # (x, y, w, h) in window coords
        self._scroll_drag_start_y = None
        # Full conversation window.
        self.turns = []  # [{"role": "user"|"gemini", "text": str}]
        self._turns_version = 0
        self.full_target = False
        self.full_anim = 0.0
        self._full_was_open = False
        self.full_scroll = 0.0
        self.full_scroll_max = 0.0
        self.full_scroll_user = False
        self.full_needs_scroll_bottom = True
        self.full_scroll_dragging = False
        self.full_scroll_drag_offset = 0.0
        self.full_scroll_drag_start_y = None
        self.full_scroll_track_rect = None
        self.full_scroll_thumb_rect = None
        self.full_view_rect = None
        self.full_hover_scrollbar = False
        self.full_hover_latest = False
        self.full_latest_rect = None
        self.full_hit_rects = {}
        self.full_hover = {}
        self.full_size = (0, 0)
        self.full_window = None
        self.full_area = None
        self.full_overlay = None
        self.full_textview = None
        self.full_surface = None
        self._full_layout_key = None
        self._full_model = None
        self._full_model_cache = {}
        self._full_metrics_cache = None
        self._full_panel_rect = None
        self._full_dirty = True
        self._last_full_draw = 0.0
        self._full_scroll_animating = False
        self._main_hidden_for_full = False
        self._tv_sized_for = None
        self._tv_wanted = False
        self._tv_focused = False
        self._composer_css = None
        self._full_measuring = False
        self.composer_height = FULL_COMPOSER_MIN_H
        # Conversation history sheet.
        self.history_items = []
        self.history_open = False
        self.history_anim = 0.0
        self.history_view_id = None
        self.history_hover = None
        self.history_row_rects = []
        self._full_kb_active = False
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
        self.hover_full = False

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
            "window.click-catcher-overlay, window.fullview-overlay "
            "{ background: transparent; }"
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
        click.connect("released", self.on_released)
        self.area.add_controller(click)
        drag = Gtk.GestureDrag()
        drag.set_button(1)
        drag.connect("drag-begin", self.on_drag_begin)
        drag.connect("drag-update", self.on_drag_update)
        drag.connect("drag-end", self.on_drag_end)
        self.area.add_controller(drag)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self.on_motion)
        motion.connect("leave", self.on_leave)
        self.area.add_controller(motion)
        scroll = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        scroll.connect("scroll", self.on_scroll)
        self.area.add_controller(scroll)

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
        self.full_center = (
            self.mx + self.card_w - FULL_FROM_RIGHT,
            self.my + CONTROL_TOP_REL,
        )
        self.text_left = self.mx + TEXT_LEFT_REL
        # Keep the right side clear for the poster sun and the control stamps.
        self.art_reserve = max(82.0, self.card_h * 0.50)
        self.text_right = self.mx + self.card_w - self.art_reserve - 18.0
        self.card = (self.mx, self.my, self.card_w, self.card_h)
        self.palette = load_palette(self.theme_path, self.overlay_cfg)
        self._full_metrics_cache = None
        self._full_model_cache = {}
        if not hasattr(self, "annotation"):
            self.annotation = AnnotationOverlay(self.app, lambda: self.palette)
        if getattr(self, "full_textview", None) is not None:
            self._update_composer_css()

    def _refresh_layout_live(self):
        old_size = (round(self.win_w, 2), round(self.win_h, 2))
        self._apply_config()
        new_size = (round(self.win_w, 2), round(self.win_h, 2))
        self._full_layout_key = None
        if new_size != old_size:
            w, h = int(round(self.win_w)), int(round(self.win_h))
            self.area.set_content_width(w)
            self.area.set_content_height(h)
            self.window.set_default_size(w, h)
            self.update_input_region()
        self.annotation.refresh()
        self._full_dirty = True

    def check_theme(self):
        mtime = self._theme_mtime()
        cfg_mtime = self._config_mtime()
        if mtime != self.theme_mtime or cfg_mtime != self.config_mtime:
            self.theme_mtime = mtime
            self.config_mtime = cfg_mtime
            self._refresh_layout_live()
            self.area.queue_draw()
            if self.full_area is not None and (self.full_target or self._full_was_open):
                self._last_full_draw = 0.0
                self.full_area.queue_draw()
        return True

    # ------------------------------------------------------------------ #
    # Layer shell / input
    # ------------------------------------------------------------------ #
    def setup_layer_shell(self):
        try:
            Gtk4LayerShell.init_for_window(self.window)
            pinned = overlay_monitor_override()
            if pinned is not None:
                Gtk4LayerShell.set_monitor(self.window, pinned)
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
        full_active = self.full_target or self._full_was_open
        if full_active:
            # The full conversation surface owns all pointer input while it is
            # up (including its open/close morph).
            if self.surface is not None:
                with contextlib.suppress(Exception):
                    self.surface.set_input_region(cairo.Region())
            self.update_full_input_region(True)
            if self.catcher is not None:
                self.catcher.set_visible(False)
            return
        self.update_full_input_region(False)
        if self.surface is None:
            return
        if self.expanded_target:
            # Only the control stamps take pointer input; the art card itself
            # stays click-through, and an outside click collapses it.
            radius = 15.0
            region = cairo.Region()
            for bx, by in (
                self.full_center,
                self.pause_center,
                self.stop_center,
            ):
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
        if self.catcher is not None:
            if self.expanded_target:
                self.catcher.present()
            else:
                self.catcher.set_visible(False)
        self.update_catcher_input_region()

    def update_full_input_region(self, active):
        surface = self.full_surface
        if surface is None:
            return
        if active:
            region = cairo.Region(cairo.RectangleInt(0, 0, 10000, 10000))
        else:
            region = cairo.Region()
        with contextlib.suppress(Exception):
            surface.set_input_region(region)

    def overlay_monitor(self):
        """The monitor the HUD is actually on (or pinned to for tests)."""
        pinned = overlay_monitor_override()
        if pinned is not None:
            return pinned
        if self.surface is not None:
            display = Gdk.Display.get_default()
            if display is not None and hasattr(display, "get_monitor_at_surface"):
                with contextlib.suppress(Exception):
                    return display.get_monitor_at_surface(self.surface)
        return None

    def ensure_full_window(self):
        """Monitor-sized surface that hosts the compact mobile-style chat."""
        if self.full_window is not None:
            return
        win = Gtk.ApplicationWindow(application=self.app)
        win.set_decorated(False)
        win.set_resizable(False)
        win.set_title("Freedive Conversation")
        win.add_css_class("fullview-overlay")
        Gtk4LayerShell.init_for_window(win)
        monitor = self.overlay_monitor()
        if monitor is not None:
            Gtk4LayerShell.set_monitor(win, monitor)
        Gtk4LayerShell.set_namespace(win, "freedive-fullview")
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

        overlay = Gtk.Overlay()
        area = Gtk.DrawingArea()
        area.set_hexpand(True)
        area.set_vexpand(True)
        area.set_draw_func(self.draw_full)
        overlay.set_child(area)

        # A real (transparent) TextView gives the composer proper IME,
        # selection, clipboard, key repeat and accessibility for free.
        tv = Gtk.TextView()
        tv.add_css_class("composer-input")
        tv.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        tv.set_accepts_tab(False)
        tv.set_hexpand(False)
        tv.set_vexpand(False)
        tv.set_halign(Gtk.Align.START)
        tv.set_valign(Gtk.Align.START)
        tv.set_left_margin(0)
        tv.set_right_margin(0)
        tv.set_top_margin(0)
        tv.set_bottom_margin(0)
        tv.set_pixels_above_lines(0)
        tv.set_pixels_below_lines(0)
        tv.set_pixels_inside_wrap(3)
        tv.set_visible(False)
        overlay.add_overlay(tv)
        win.set_child(overlay)

        self._composer_css = Gtk.CssProvider()
        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display,
                self._composer_css,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1,
            )
        self.full_overlay = overlay
        self.full_textview = tv
        self._update_composer_css()
        buf = tv.get_buffer()
        buf.connect("changed", self.on_composer_changed)
        key = Gtk.EventControllerKey()
        key.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        key.connect("key-pressed", self.on_full_key_pressed)
        tv.add_controller(key)
        focus = Gtk.EventControllerFocus()
        focus.connect("enter", self.on_composer_focus_in)
        focus.connect("leave", self.on_composer_focus_out)
        tv.add_controller(focus)
        win_key = Gtk.EventControllerKey()
        win_key.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        win_key.connect("key-pressed", self.on_full_window_key)
        win.add_controller(win_key)

        if monitor is not None:
            geo = monitor.get_geometry()
            win.set_default_size(max(1, int(geo.width)), max(1, int(geo.height)))
        else:
            win.set_default_size(1536, 864)
        click = Gtk.GestureClick()
        click.set_button(1)
        click.connect("pressed", self.on_full_pressed)
        click.connect("released", self.on_full_released)
        area.add_controller(click)
        drag = Gtk.GestureDrag()
        drag.set_button(1)
        drag.connect("drag-begin", self.on_full_drag_begin)
        drag.connect("drag-update", self.on_full_drag_update)
        drag.connect("drag-end", self.on_full_drag_end)
        area.add_controller(drag)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self.on_full_motion)
        motion.connect("leave", self.on_full_leave)
        area.add_controller(motion)
        scroll = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        scroll.connect("scroll", self.on_full_scroll)
        area.add_controller(scroll)
        win.connect("realize", self.on_full_realize)
        self.full_window = win
        self.full_area = area

    def on_full_realize(self, win):
        self.full_surface = win.get_surface()
        self.update_full_input_region(self.full_target or self._full_was_open)
        if self.full_area is not None:
            self.full_area.queue_draw()

    def _update_composer_css(self):
        css = self._composer_css
        if css is None:
            return
        pal = self.palette
        pc = self._panel_colors()
        fg = pc["text"]
        caret = mix(pal["accent"], (255, 248, 240), 0.25 if not pal["is_light"] else 0.0)
        sel = mix(pal["accent"], pal["bg"], 0.22)
        sel_fg = (24, 20, 22) if luminance(sel) > 0.6 else (255, 250, 244)
        rules = (
            "textview.composer-input, textview.composer-input > text {"
            " background-color: transparent; background-image: none;"
            f' font-family: "{UI_FONT}", sans-serif; font-size: 15.5px;'
            f" color: rgb({int(fg[0])},{int(fg[1])},{int(fg[2])});"
            f" caret-color: rgb({int(caret[0])},{int(caret[1])},{int(caret[2])});"
            "}\n"
            "textview.composer-input > text > selection {"
            f" background-color: rgb({int(sel[0])},{int(sel[1])},{int(sel[2])});"
            f" color: rgb({int(sel_fg[0])},{int(sel_fg[1])},{int(sel_fg[2])});"
            "}"
        )
        with contextlib.suppress(Exception):
            css.load_from_data(rules)

    def _set_full_keyboard(self, active):
        if self.full_window is None:
            return
        mode = (
            Gtk4LayerShell.KeyboardMode.EXCLUSIVE
            if active
            else Gtk4LayerShell.KeyboardMode.NONE
        )
        with contextlib.suppress(Exception):
            Gtk4LayerShell.set_keyboard_mode(self.full_window, mode)
            self._full_kb_active = active

    def _layout_full_textview(self, force=False):
        tv = self.full_textview
        if tv is None or self.full_size[0] <= 0 or self.full_size[1] <= 0:
            return
        m = self._full_metrics(self.full_size[0], self.full_size[1])
        key = (
            int(round(m["tv_x"])),
            int(round(m["tv_y"])),
            int(round(m["tv_w"])),
            int(round(m["tv_h"])),
        )
        if not force and key == self._tv_sized_for:
            return
        self._tv_sized_for = key
        tv.set_size_request(key[2], key[3])
        tv.set_margin_start(key[0])
        tv.set_margin_top(key[1])

    def _focus_composer(self):
        if self.full_textview is not None and self._tv_wanted:
            with contextlib.suppress(Exception):
                self.full_textview.grab_focus()
        return False

    def _sync_full_textview(self):
        tv = self.full_textview
        if tv is None:
            return
        should_show = bool(
            self.full_target
            and self.full_anim >= 0.965
            and not self.history_open
            and self.history_view_id is None
            and not self.leaving
        )
        if should_show == self._tv_wanted:
            return
        self._tv_wanted = should_show
        if should_show:
            self._layout_full_textview(force=True)
            tv.set_visible(True)
            GLib.idle_add(self._focus_composer)
        else:
            tv.set_visible(False)
            self._tv_focused = False
            if self.full_window is not None:
                with contextlib.suppress(Exception):
                    self.full_window.set_focus(None)

    def on_composer_focus_in(self, _controller):
        self._tv_focused = True
        self._full_dirty = True
        if self.full_area is not None:
            self.full_area.queue_draw()

    def on_composer_focus_out(self, _controller):
        self._tv_focused = False
        self._full_dirty = True
        if self.full_area is not None:
            self.full_area.queue_draw()

    def on_composer_changed(self, buffer):
        if self.full_textview is None or self._full_measuring:
            return
        m = None
        if self.full_size[0] > 0 and self.full_size[1] > 0:
            m = self._full_metrics(self.full_size[0], self.full_size[1])
        tv_w = m["tv_w"] if m else 300.0
        tv_x = m["tv_x"] if m else 0.0
        tv_y = m["tv_y"] if m else 0.0
        self._full_measuring = True
        try:
            # Widget.measure() includes margins, so ask for a width that
            # accounts for the horizontal offset and subtract the vertical
            # offset from the returned height.
            _min_h, nat_h, _mb, _nb = self.full_textview.measure(
                Gtk.Orientation.VERTICAL, int(max(60, tv_w + tv_x))
            )
        except Exception:
            nat_h = 22.0
        self._full_measuring = False
        text_h = max(22.0, float(nat_h or 22.0) - float(tv_y))
        new_h = max(
            FULL_COMPOSER_MIN_H,
            min(FULL_COMPOSER_MAX_H, text_h + 26.0),
        )
        if abs(new_h - self.composer_height) > 0.4:
            self.composer_height = new_h
            self._full_metrics_cache = None
            self._layout_full_textview(force=True)
        self._full_dirty = True
        if self.full_area is not None:
            self.full_area.queue_draw()

    def on_composer_buffer_text(self):
        tv = self.full_textview
        if tv is None:
            return ""
        buf = tv.get_buffer()
        return buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)

    def on_full_window_key(self, _controller, keyval, _keycode, state):
        if not self.full_target or self.leaving:
            return False
        if keyval == Gdk.KEY_Escape:
            self.full_back()
            return True
        return False

    def on_full_key_pressed(self, _controller, keyval, _keycode, state):
        if not self.full_target or self.leaving:
            return False
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and not shift and not ctrl:
            self.send_typed()
            return True
        return False

    def send_typed(self):
        tv = self.full_textview
        if tv is None or not self.full_target:
            return
        buf = tv.get_buffer()
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False).strip()
        if not text:
            return
        buf.set_text("", -1)
        if self.demo:
            self._demo_typed(text)
        else:
            with contextlib.suppress(Exception):
                sys.stdout.write(
                    json.dumps({"type": "send", "text": text}, ensure_ascii=False) + "\n"
                )
                sys.stdout.flush()
        self._full_dirty = True
        if self.full_area is not None:
            self.full_area.queue_draw()

    def _demo_typed(self, text):
        def add(role, body):
            parsed = [dict(t) for t in self.turns]
            parsed.append({"role": role, "text": body})
            self.apply_event(
                {
                    "type": "transcript",
                    "user": body if role == "user" else self.user_text,
                    "gemini": body if role == "gemini" else self.gemini_text,
                    "turns": [[t["role"], t["text"]] for t in parsed],
                }
            )

        add("user", text)
        GLib.timeout_add(
            900,
            lambda: (add("gemini", "This is a local demo reply."), False)[1],
        )

    def request_history(self):
        if self.demo:
            return
        with contextlib.suppress(Exception):
            sys.stdout.write(json.dumps({"type": "history_request"}) + "\n")
            sys.stdout.flush()

    def ensure_catcher(self):
        """Full-monitor transparent layer that catches clicks outside the card."""
        if self.catcher is not None:
            return
        win = Gtk.ApplicationWindow(application=self.app)
        win.set_title("Freedive Outside Click")
        win.add_css_class("click-catcher-overlay")
        Gtk4LayerShell.init_for_window(win)
        monitor = self.overlay_monitor()
        if monitor is not None:
            Gtk4LayerShell.set_monitor(win, monitor)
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
        if (
            self.expanded_target
            and not self.leaving
            and not self.full_target
            and not self._full_was_open
        ):
            dbg("outside click", round(x, 1), round(y, 1))
            self.set_expanded(False)
            chimes.play("close", self.sound_enabled)

    def set_expanded(self, expanded):
        if not expanded and self.full_target:
            self.set_full(False)
        if expanded == self.expanded_target:
            return
        self.expanded_target = expanded
        self.hover_orb = False
        self.hover_pause = False
        self.hover_stop = False
        self.hover_full = False
        self.hover_scrollbar = False
        self.scroll_dragging = False
        self._scroll_drag_start_y = None
        if expanded:
            self.ensure_catcher()
        self.update_input_region()
        self.area.queue_draw()

    @staticmethod
    def _empty_hover():
        return {
            "back": False,
            "stop": False,
            "breadcrumb": False,
            "mic": False,
            "send": False,
            "live": False,
        }

    def set_full(self, full):
        full = bool(full)
        if full == self.full_target:
            return
        if full:
            if self.leaving:
                return
            if not self.expanded_target:
                self.set_expanded(True)
            self.ensure_full_window()
            self.full_target = True
            self._full_was_open = True
            self.history_open = False
            self.history_view_id = None
            self.history_anim = 0.0
            self.history_hover = None
            self.history_row_rects = []
            self.full_needs_scroll_bottom = True
            self.full_scroll_user = False
            self.full_scroll_dragging = False
            self.full_scroll_drag_start_y = None
            self.full_hover = self._empty_hover()
            self.full_hover_scrollbar = False
            self.full_hover_latest = False
            self.full_latest_rect = None
            self._full_dirty = True
            self._set_full_keyboard(True)
            self.full_window.present()
            self.update_input_region()
            self.area.queue_draw()
            self._sync_full_textview()
            self.full_area.queue_draw()
        else:
            self.full_target = False
            self.history_open = False
            self.history_hover = None
            self.full_scroll_dragging = False
            self.full_scroll_drag_start_y = None
            self.full_hover = self._empty_hover()
            self.full_hover_scrollbar = False
            self.full_hover_latest = False
            self._full_dirty = True
            self._set_full_keyboard(False)
            self._sync_full_textview()
            self.area.queue_draw()
            self.full_area.queue_draw()

    def toggle_history(self):
        if self.history_open:
            self.history_open = False
            self.history_hover = None
        else:
            self.history_open = True
            self.history_hover = None
            self.full_scroll = 0.0
            self.full_scroll_max = 0.0
            self.full_scroll_user = False
            self.full_needs_scroll_bottom = False
            self.request_history()
        self._full_dirty = True
        self._sync_full_textview()
        if self.full_area is not None:
            self.full_area.queue_draw()

    def select_history(self, item_id):
        self.history_open = False
        self.history_hover = None
        self.history_view_id = None if item_id == "__live__" else item_id
        self.full_scroll = 0.0
        self.full_scroll_max = 0.0
        self.full_scroll_user = False
        self.full_needs_scroll_bottom = True
        self._full_dirty = True
        self._sync_full_textview()
        if self.full_area is not None:
            self.full_area.queue_draw()

    def exit_history(self):
        if not self.history_open and self.history_view_id is None:
            return
        self.history_open = False
        self.history_view_id = None
        self.history_hover = None
        self.full_scroll = 0.0
        self.full_scroll_max = 0.0
        self.full_scroll_user = False
        self.full_needs_scroll_bottom = True
        self._full_dirty = True
        self._sync_full_textview()
        if self.full_area is not None:
            self.full_area.queue_draw()

    def full_back(self):
        if self.history_open or self.history_view_id is not None:
            self.exit_history()
            return
        self.set_full(False)
        chimes.play("close", self.sound_enabled)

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

    def full_hit(self, x, y):
        return math.hypot(x - self.full_center[0], y - self.full_center[1]) <= CONTROL_RADIUS + 1.5

    def on_pressed(self, _gesture, _n_press, x, y):
        dbg("pressed", round(x, 1), round(y, 1), "expanded", self.expanded_target)
        if self.leaving or self._full_was_open:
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
        if self.full_hit(x, y):
            self.set_full(True)
            chimes.play("open", self.sound_enabled)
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
        self._full_dirty = True
        self.area.queue_draw()
        if self.full_area is not None and (self.full_target or self._full_was_open):
            self.full_area.queue_draw()
        if self.demo:
            chimes.play("pause" if self.paused else "resume", self.sound_enabled)
        if not self.demo:
            with contextlib.suppress(Exception):
                os.kill(os.getppid(), signal.SIGUSR1)

    def _gemini_scroll_bounds(self):
        return 0.0, max(0.0, float(self.gemini_scroll_max))

    def _set_gemini_scroll(self, value, user=False):
        lo, hi = self._gemini_scroll_bounds()
        self.gemini_scroll = max(lo, min(hi, float(value)))
        if user:
            # Resume auto-follow when the user scrolls back to the bottom.
            self.gemini_scroll_user = self.gemini_scroll < (hi - 0.5)
        else:
            self.gemini_scroll_user = False

    def _point_in_rect(self, x, y, rect):
        if not rect:
            return False
        rx, ry, rw, rh = rect
        return rx <= x <= rx + rw and ry <= y <= ry + rh

    def _scrollbar_hit_rect(self):
        r = self.scroll_track_rect
        if not r:
            return None
        x, y, w, h = r
        pad = max(0.0, (SCROLLBAR_HIT_W - w) / 2.0)
        return (x - pad, y - 2.0, w + pad * 2.0, h + 4.0)

    def _scroll_to_track_y(self, thumb_top_y):
        track = self.scroll_track_rect
        thumb = self.scroll_thumb_rect
        if not track or not thumb or self.gemini_scroll_max <= 0.0:
            return
        _track_x, track_y, _track_w, track_h = track
        thumb_h = thumb[3]
        travel = max(1.0, track_h - thumb_h)
        pos = max(0.0, min(travel, thumb_top_y - track_y))
        self._set_gemini_scroll((pos / travel) * self.gemini_scroll_max, user=True)
        self.area.queue_draw()

    def on_scroll(self, _controller, _dx, dy):
        if not self.expanded_target or self.leaving:
            return False
        if self.gemini_scroll_max <= 0.0 or not self.gemini_view_rect:
            return False
        x, y = self.mouse
        over_view = self._point_in_rect(x, y, self.gemini_view_rect)
        over_bar = self._point_in_rect(x, y, self._scrollbar_hit_rect())
        if not (over_view or over_bar):
            return False
        # dy > 0 means scroll down in GTK.
        self._set_gemini_scroll(self.gemini_scroll + dy * 36.0, user=True)
        self.area.queue_draw()
        return True

    def on_drag_begin(self, gesture, start_x, start_y):
        self.scroll_dragging = False
        self._scroll_drag_start_y = None
        if not self.expanded_target or self.leaving or self.gemini_scroll_max <= 0.0:
            return
        hit = self._scrollbar_hit_rect()
        if not hit or not self._point_in_rect(start_x, start_y, hit):
            return
        self.scroll_dragging = True
        self._scroll_drag_start_y = start_y
        thumb = self.scroll_thumb_rect
        track = self.scroll_track_rect
        if thumb and track and self._point_in_rect(start_x, start_y, thumb):
            self.scroll_drag_offset = start_y - thumb[1]
        elif track:
            thumb_h = thumb[3] if thumb else SCROLLBAR_MIN_THUMB
            self.scroll_drag_offset = thumb_h / 2.0
            self._scroll_to_track_y(start_y - self.scroll_drag_offset)
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        self.area.queue_draw()

    def on_drag_update(self, _gesture, offset_x, offset_y):
        if not self.scroll_dragging or not self.scroll_track_rect:
            return
        if self._scroll_drag_start_y is None:
            return
        y = self._scroll_drag_start_y + offset_y
        self._scroll_to_track_y(y - self.scroll_drag_offset)

    def on_drag_end(self, _gesture, _offset_x, _offset_y):
        if self.scroll_dragging:
            self.scroll_dragging = False
            self._scroll_drag_start_y = None
            self.area.queue_draw()

    def on_released(self, _gesture, _n_press, _x, _y):
        # Keep drag state consistent if a click release happens without drag-end.
        if self.scroll_dragging:
            self.scroll_dragging = False
            self._scroll_drag_start_y = None

    def on_motion(self, _controller, x, y):
        self.mouse = (x, y)
        hover_orb = (
            self.in_collapsed_pill(x, y) if not self.expanded_target else False
        )
        hover_pause = self.expanded_target and self.pause_hit(x, y)
        hover_stop = self.expanded_target and self.stop_hit(x, y)
        hover_full = self.expanded_target and self.full_hit(x, y)
        hover_scrollbar = (
            self.expanded_target
            and self.gemini_scroll_max > 0.0
            and self._point_in_rect(x, y, self._scrollbar_hit_rect())
        )
        if (
            hover_orb != self.hover_orb
            or hover_pause != self.hover_pause
            or hover_stop != self.hover_stop
            or hover_full != self.hover_full
            or hover_scrollbar != self.hover_scrollbar
        ):
            self.hover_orb = hover_orb
            self.hover_pause = hover_pause
            self.hover_stop = hover_stop
            self.hover_full = hover_full
            self.hover_scrollbar = hover_scrollbar
            self.area.queue_draw()
        pointer = (
            "pointer"
            if (hover_orb or hover_pause or hover_stop or hover_full)
            else "default"
        )
        with contextlib.suppress(Exception):
            self.area.set_cursor_from_name(pointer)

    def on_leave(self, _controller):
        if (
            self.hover_orb
            or self.hover_pause
            or self.hover_stop
            or self.hover_full
            or self.hover_scrollbar
        ):
            self.hover_orb = False
            self.hover_pause = False
            self.hover_stop = False
            self.hover_full = False
            self.hover_scrollbar = False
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

    @staticmethod
    def _parse_turns(raw):
        parsed = []
        if not isinstance(raw, (list, tuple)):
            return parsed
        for item in raw:
            if isinstance(item, dict):
                role, text = item.get("role"), item.get("text")
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                role, text = item[0], item[1]
            else:
                continue
            role_text = str(role or "").strip().lower()
            text_value = str(text or "").strip()
            if not text_value:
                continue
            is_user = role_text in ("you", "user", "me", "human")
            parsed.append(
                {
                    "role": "user" if is_user else "gemini",
                    "text": text_value,
                }
            )
        return parsed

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
            self._full_dirty = True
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
                    self.gemini_scroll_user = False
                self.gemini_anim = min(self.gemini_anim, float(len(new_gemini)))
                self.gemini_text = new_gemini
                if not new_gemini:
                    self.gemini_scroll = 0.0
                    self.gemini_vel = 0.0
                    self.gemini_scroll_user = False
            if isinstance(event.get("turns"), list):
                parsed = self._parse_turns(event["turns"])
                if parsed != self.turns:
                    old_count = len(self.turns)
                    self.turns = parsed
                    self._turns_version += 1
                    self._full_layout_key = None
                    self._full_model = None
                    self._full_dirty = True
                    if not parsed:
                        self.full_scroll = 0.0
                        self.full_scroll_max = 0.0
                        self.full_scroll_user = False
                        self.full_needs_scroll_bottom = True
                    elif len(parsed) > old_count or old_count == 0:
                        # New exchange arrives: follow the latest message again.
                        self.full_scroll_user = False
        elif kind == "history":
            items = []
            raw_items = event.get("items")
            if isinstance(raw_items, list):
                for entry in raw_items:
                    if not isinstance(entry, dict):
                        continue
                    item_id = str(entry.get("id") or "").strip()
                    if not item_id:
                        continue
                    items.append(
                        {
                            "id": item_id,
                            "title": str(entry.get("title") or "Earlier session").strip(),
                            "preview": str(entry.get("preview") or "").strip(),
                            "turns": self._parse_turns(entry.get("turns")),
                        }
                    )
            self.history_items = items[:30]
            if self.history_view_id is not None and not any(
                item["id"] == self.history_view_id for item in self.history_items
            ):
                self.history_view_id = None
            self._full_model_cache = {}
            self._full_dirty = True
            if self.full_area is not None and (self.full_target or self._full_was_open):
                self.full_area.queue_draw()
        elif kind == "annotation":
            self.annotation.show(event)
        elif kind == "expanded":
            self.set_expanded(bool(event.get("value")))
        elif kind == "full":
            self.set_full(bool(event.get("value")))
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
        full_active = self._full_was_open or self.full_target
        if full_active:
            target_full = 1.0 if self.full_target else 0.0
            if self.full_anim != target_full:
                self.full_anim += (target_full - self.full_anim) * (
                    1.0 - math.exp(-dt * 13.5)
                )
                if abs(target_full - self.full_anim) < 0.002:
                    self.full_anim = target_full
                self._full_dirty = True
            if not self.full_target and self.full_anim <= 0.001:
                self.full_anim = 0.0
                self._full_was_open = False
                if self.full_window is not None:
                    self.full_window.set_visible(False)
                self.update_input_region()
                self.area.queue_draw()
            h_target = 1.0 if self.history_open else 0.0
            if self.history_anim != h_target:
                self.history_anim += (h_target - self.history_anim) * (
                    1.0 - math.exp(-dt * 18.0)
                )
                if abs(h_target - self.history_anim) < 0.002:
                    self.history_anim = h_target
                self._full_dirty = True
            self._sync_full_textview()
            if self.full_window is not None:
                streaming = (
                    self.user_vel > 0.5
                    or self.gemini_vel > 0.5
                    or abs(self.user_anim - len(self.user_text)) > 0.01
                    or abs(self.gemini_anim - len(self.gemini_text)) > 0.01
                )
                color_moving = any(
                    abs(self.cur_color[i] - target_color[i]) > 0.6
                    for i in range(3)
                )
                animating = (
                    self.full_anim != target_full
                    or self.history_anim != h_target
                    or self._full_scroll_animating
                )
                voice_moving = max(self.disp_mic, self.disp_out) > 0.006
                need = self._full_dirty or animating or (
                    self.full_target and (streaming or color_moving or voice_moving)
                )
                now_mono = time.monotonic()
                # The panel is mostly static: paint at ~30 fps only while
                # something changes, and stay completely idle otherwise.
                if need and (now_mono - self._last_full_draw) >= (1.0 / 32.0):
                    self._last_full_draw = now_mono
                    self._full_dirty = False
                    self.full_area.queue_draw()
        if self.leaving:
            self.reveal = max(0.0, self.reveal - dt / 0.22)
            if self.reveal <= 0.001:
                self.app.quit()
                return False
        else:
            self.reveal = min(1.0, self.reveal + dt / 0.30)
        # While the chat panel is fully up the main overlay is invisible.
        # Repaint one final, cleared frame so the old card does not linger
        # underneath the chat scrim.
        if full_active and self.full_anim > 0.52:
            if not self._main_hidden_for_full:
                self._main_hidden_for_full = True
                self.area.queue_draw()
        else:
            self._main_hidden_for_full = False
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
        reveal *= 1.0 - smoothstep(0.0, 0.5, self.full_anim)
        if reveal <= 0.001:
            # GtkDrawingArea keeps its last buffer, so erase it explicitly
            # instead of leaving a stale card behind the chat panel.
            cr.save()
            cr.set_operator(cairo.OPERATOR_CLEAR)
            cr.paint()
            cr.restore()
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
        x, y, w, h, rad = geom[:5]
        self.paint_art_surface(cr, x, y, w, h, rad, self.expand, energy)

    def paint_art_surface(
        self, cr, x, y, w, h, rad, open_e, energy, full_morph=None
    ):
        """Shared sunset poster surface: card or full-window backdrop."""
        is_full = full_morph is not None
        e = smoothstep(0.0, 1.0, open_e)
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
        if not is_full:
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
        if is_full:
            body_alpha = 1.0
        else:
            body_alpha = 0.94
            if pal.get("card_opacity") is not None:
                body_alpha = float(pal["card_opacity"])
            body_alpha = max(0.72, min(1.0, body_alpha))

        pill_top, pill_mid, pill_bot = (21, 21, 25), (11, 11, 15), (6, 6, 9)
        top = mix(pill_top, art_top, e)
        mid = mix(pill_mid, art_mid, e)
        bottom = mix(pill_bot, art_bot, e)
        alpha = 1.0 if is_full else lerp(0.975, body_alpha, e)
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
        if is_full:
            card_weight = 1.0 - smoothstep(0.12, 0.50, full_morph)
            full_weight = 1.0 - card_weight
        else:
            card_weight = 1.0
            full_weight = 0.0
        if card_weight > 0.001:
            reserve = max(82.0, self.card_h * 0.50)
            clear_a = max(0.30, min(0.86, (w - reserve - 20.0) / w))
            clear_b = min(0.97, clear_a + 0.10)
            scrim = cairo.LinearGradient(x, 0.0, x + w, 0.0)
            cw = card_weight * e
            scrim.add_color_stop_rgba(0.0, ink[0] / 255, ink[1] / 255, ink[2] / 255, 0.50 * cw)
            scrim.add_color_stop_rgba(0.05, ink[0] / 255, ink[1] / 255, ink[2] / 255, 0.56 * cw)
            scrim.add_color_stop_rgba(clear_a, ink[0] / 255, ink[1] / 255, ink[2] / 255, 0.48 * cw)
            scrim.add_color_stop_rgba(clear_b, ink[0] / 255, ink[1] / 255, ink[2] / 255, 0.02 * cw)
            scrim.add_color_stop_rgba(1.0, ink[0] / 255, ink[1] / 255, ink[2] / 255, 0.0)
            cr.set_source(scrim)
            cr.rectangle(x, y, w, h)
            cr.fill()
        if full_weight > 0.001:
            # No frame or bubble boxes: a soft full-bleed scrim keeps the
            # conversation legible while the poster art stays visible.
            fw = full_weight
            scrim = mix(ink, (6, 7, 15), 0.72) if light else ink
            scrim_r, scrim_g, scrim_b = (
                scrim[0] / 255, scrim[1] / 255, scrim[2] / 255
            )
            core_alpha = (0.52 if light else 0.42) * fw
            rgba(cr, scrim, core_alpha)
            cr.rectangle(x, y, w, h)
            cr.fill()
            top_band = min(h * 0.22, 170.0)
            top_wash = cairo.LinearGradient(0.0, y, 0.0, y + top_band)
            top_wash.add_color_stop_rgba(0.0, scrim_r, scrim_g, scrim_b, 0.72 * fw)
            top_wash.add_color_stop_rgba(1.0, scrim_r, scrim_g, scrim_b, 0.0)
            cr.set_source(top_wash)
            cr.rectangle(x, y, w, top_band)
            cr.fill()
            bot_band = min(h * 0.30, 240.0)
            bot_wash = cairo.LinearGradient(0.0, y + h - bot_band, 0.0, y + h)
            bot_wash.add_color_stop_rgba(0.0, scrim_r, scrim_g, scrim_b, 0.0)
            bot_wash.add_color_stop_rgba(1.0, scrim_r, scrim_g, scrim_b, 0.76 * fw)
            cr.set_source(bot_wash)
            cr.rectangle(x, y + h - bot_band, w, bot_band)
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

    def draw_control_stamp(self, cr, center, hovered, half=CONTROL_RADIUS):
        """Small squared ink stamp used for every control in card and full view."""
        pal = self.palette
        accent = pal["accent"]
        gold = pal["yellow"]
        fg_soft = (243, 232, 221)
        paper_ink = mix(pal["bg_deep"], (6, 7, 15), 0.45)
        cx, cy = center
        size = half * 2.0
        scale = half / CONTROL_RADIUS
        rad = 7.0 * scale
        cr.save()
        cr.translate(cx - half, cy - half)
        if hovered:
            glow = cairo.RadialGradient(
                half, half, 4.0 * scale, half, half, half * 2.2
            )
            glow.add_color_stop_rgba(0.0, gold[0] / 255, gold[1] / 255, gold[2] / 255, 0.26)
            glow.add_color_stop_rgba(1.0, gold[0] / 255, gold[1] / 255, gold[2] / 255, 0.0)
            cr.set_source(glow)
            cr.arc(half, half, half * 2.2, 0.0, 2.0 * math.pi)
            cr.fill()
        rounded_rect(cr, 0.0, 0.0, size, size, rad)
        fill = cairo.LinearGradient(0.0, 0.0, 0.0, size)
        if hovered:
            fill.add_color_stop_rgba(0.0, gold[0] / 255, gold[1] / 255, gold[2] / 255, 0.98)
            fill.add_color_stop_rgba(1.0, accent[0] / 255, accent[1] / 255, accent[2] / 255, 0.96)
        else:
            fill.add_color_stop_rgba(0.0, paper_ink[0] / 255, paper_ink[1] / 255, paper_ink[2] / 255, 0.80)
            fill.add_color_stop_rgba(1.0, 4 / 255.0, 4 / 255.0, 9 / 255.0, 0.88)
        cr.set_source(fill)
        cr.fill()
        rounded_rect(cr, 0.5, 0.5, size - 1.0, size - 1.0, max(1.0, rad - 0.5))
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
        inset = 7.0 * scale
        lip = cairo.LinearGradient(inset, 0.0, size - inset, 0.0)
        lip.add_color_stop_rgba(0.0, 1, 1, 1, 0.0)
        lip.add_color_stop_rgba(0.35, 1, 1, 1, 0.38 if not hovered else 0.75)
        lip.add_color_stop_rgba(1.0, 1, 1, 1, 0.0)
        cr.set_source(lip)
        cr.set_line_width(0.9)
        cr.move_to(inset, 1.25 * scale)
        cr.line_to(size - inset, 1.25 * scale)
        cr.stroke()
        cr.restore()
        if hovered:
            return paper_ink
        return fg_soft

    def _draw_arrow_icon(self, cr, cx, cy, color, inward, scale=1.0):
        """Four diagonal arrows: expand outward, or collapse back inward."""
        rgba(cr, color, 0.97)
        cr.save()
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_width(1.6 * (0.85 + 0.15 * scale))
        for sx in (-1.0, 1.0):
            for sy in (-1.0, 1.0):
                if inward:
                    outer = 5.6 * scale
                    inner = 1.7 * scale
                    cr.move_to(cx + sx * outer, cy + sy * outer)
                    cr.line_to(cx + sx * inner, cy + sy * inner)
                    head = 2.4 * scale
                    cr.move_to(cx + sx * inner, cy + sy * inner)
                    cr.line_to(cx + sx * (inner + head), cy + sy * inner)
                    cr.move_to(cx + sx * inner, cy + sy * inner)
                    cr.line_to(cx + sx * inner, cy + sy * (inner + head))
                else:
                    inner = 1.6 * scale
                    outer = 5.3 * scale
                    cr.move_to(cx + sx * inner, cy + sy * inner)
                    cr.line_to(cx + sx * outer, cy + sy * outer)
                    head = 2.3 * scale
                    cr.move_to(cx + sx * outer, cy + sy * outer)
                    cr.line_to(cx + sx * (outer - head), cy + sy * outer)
                    cr.move_to(cx + sx * outer, cy + sy * outer)
                    cr.line_to(cx + sx * outer, cy + sy * (outer - head))
                cr.stroke()
        cr.restore()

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

        # Small squared ink stamps for open-conversation, pause/play and stop.
        pause_color = self.draw_control_stamp(cr, self.pause_center, self.hover_pause)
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

        stop_color = self.draw_control_stamp(cr, self.stop_center, self.hover_stop)
        sx, sy = self.stop_center
        rounded_rect(cr, sx - 3.4, sy - 3.4, 6.8, 6.8, 1.7)
        rgba(cr, stop_color, 0.97)
        cr.fill()

        expand_color = self.draw_control_stamp(cr, self.full_center, self.hover_full)
        fx, fy = self.full_center
        self._draw_arrow_icon(cr, fx, fy, expand_color, inward=False, scale=0.86)

        # User line: compact, single-line, on the same row as the controls.
        uy = card_y + USER_TOP_REL
        user_x = text_x + 30.0
        user_right = self.full_center[0] - CONTROL_RADIUS - 11.0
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
        self.gemini_view_rect = None
        self.scroll_track_rect = None
        self.scroll_thumb_rect = None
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
            scroll_max = max(0.0, total_h - visible_h)
            self.gemini_scroll_max = scroll_max
            view_x = text_x - 2.0
            view_y = gy - 1.0
            view_w = text_w + 4.0
            view_h = visible_h + 1.0
            self.gemini_view_rect = (view_x, view_y, view_w, view_h)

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

            if scroll_max > 0.0:
                # Auto-follow the streaming caret unless the user scrolled up.
                if self.gemini_scroll_user and not self.scroll_dragging:
                    if self.gemini_scroll >= (scroll_max - 0.5):
                        self.gemini_scroll_user = False
                if not self.gemini_scroll_user:
                    target_scroll = max(0.0, min(scroll_max, revealed_bottom - visible_h))
                    dt = self._dt
                    # Glide smoothly toward the target scroll; never snap mid-answer.
                    self.gemini_scroll += (target_scroll - self.gemini_scroll) * (
                        1.0 - math.exp(-dt * 8.5)
                    )
                    if abs(target_scroll - self.gemini_scroll) < 0.08:
                        self.gemini_scroll = target_scroll
                self.gemini_scroll = max(0.0, min(scroll_max, self.gemini_scroll))
            else:
                self.gemini_scroll = 0.0
                self.gemini_scroll_user = False

            if idx > 0:
                cr.save()
                cr.rectangle(view_x, view_y, view_w, view_h)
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

            # Vertical scrollbar for overflowed result text.
            if scroll_max > 0.0:
                track_x = card_x + card_w - CARD_MARGIN_X - SCROLLBAR_MARGIN_RIGHT - SCROLLBAR_W
                track_y = view_y + 2.0
                track_h = max(8.0, view_h - 4.0)
                thumb_h = max(SCROLLBAR_MIN_THUMB, track_h * (visible_h / max(visible_h, total_h)))
                thumb_h = min(track_h, thumb_h)
                travel = max(0.0, track_h - thumb_h)
                thumb_y = track_y + (0.0 if travel <= 0 else (self.gemini_scroll / scroll_max) * travel)
                self.scroll_track_rect = (track_x, track_y, SCROLLBAR_W, track_h)
                self.scroll_thumb_rect = (track_x, thumb_y, SCROLLBAR_W, thumb_h)

                track_alpha = 0.10 if (self.hover_scrollbar or self.scroll_dragging) else 0.06
                thumb_alpha = 0.42 if (self.hover_scrollbar or self.scroll_dragging) else 0.24
                rounded_rect(cr, track_x, track_y, SCROLLBAR_W, track_h, SCROLLBAR_W / 2.0)
                rgba(cr, fg_muted, track_alpha)
                cr.fill()
                rounded_rect(cr, track_x, thumb_y, SCROLLBAR_W, thumb_h, SCROLLBAR_W / 2.0)
                rgba(cr, mix(fg_soft, accent, 0.35), thumb_alpha)
                cr.fill()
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
    # Mobile-style conversation panel
    # ------------------------------------------------------------------ #
    def _set_full_scroll(self, value, user=False):
        hi = max(0.0, float(self.full_scroll_max))
        self.full_scroll = max(0.0, min(hi, float(value)))
        if user:
            self.full_scroll_user = self.full_scroll < (hi - 0.5)
        else:
            self.full_scroll_user = False

    def _full_scrollbar_hit_rect(self):
        r = self.full_scroll_track_rect
        if not r:
            return None
        x, y, w, h = r
        pad = max(0.0, (FULL_SCROLLBAR_HIT_W - w) / 2.0)
        return (x - pad, y - 3.0, w + pad * 2.0, h + 6.0)

    def _full_scroll_to_track_y(self, thumb_top_y):
        track = self.full_scroll_track_rect
        thumb = self.full_scroll_thumb_rect
        if not track or not thumb or self.full_scroll_max <= 0.0:
            return
        _tx, ty, _tw, th = track
        thumb_h = thumb[3]
        travel = max(1.0, th - thumb_h)
        pos = max(0.0, min(travel, thumb_top_y - ty))
        self._set_full_scroll((pos / travel) * self.full_scroll_max, user=True)
        if self.full_area is not None:
            self.full_area.queue_draw()

    def on_full_scroll(self, _controller, _dx, dy):
        if (
            not self.full_target
            or self.leaving
            or self.full_anim < 0.55
            or self.full_scroll_max <= 0.0
        ):
            return False
        self._set_full_scroll(self.full_scroll + dy * 56.0, user=True)
        self._full_dirty = True
        if self.full_area is not None:
            self.full_area.queue_draw()
        return True

    def on_full_drag_begin(self, gesture, start_x, start_y):
        self.full_scroll_dragging = False
        self.full_scroll_drag_start_y = None
        if (
            not self.full_target
            or self.leaving
            or self.full_anim < 0.55
            or self.full_scroll_max <= 0.0
        ):
            return
        hit = self._full_scrollbar_hit_rect()
        if not hit or not self._point_in_rect(start_x, start_y, hit):
            return
        self.full_scroll_dragging = True
        self.full_scroll_drag_start_y = start_y
        thumb = self.full_scroll_thumb_rect
        track = self.full_scroll_track_rect
        if thumb and track and self._point_in_rect(start_x, start_y, thumb):
            self.full_scroll_drag_offset = start_y - thumb[1]
        elif track:
            thumb_h = thumb[3] if thumb else FULL_SCROLLBAR_MIN_THUMB
            self.full_scroll_drag_offset = thumb_h / 2.0
            self._full_scroll_to_track_y(start_y - self.full_scroll_drag_offset)
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        if self.full_area is not None:
            self.full_area.queue_draw()

    def on_full_drag_update(self, _gesture, _offset_x, offset_y):
        if not self.full_scroll_dragging or not self.full_scroll_track_rect:
            return
        if self.full_scroll_drag_start_y is None:
            return
        y = self.full_scroll_drag_start_y + offset_y
        self._full_scroll_to_track_y(y - self.full_scroll_drag_offset)

    def on_full_drag_end(self, _gesture, _offset_x, _offset_y):
        if self.full_scroll_dragging:
            self.full_scroll_dragging = False
            self.full_scroll_drag_start_y = None
            if self.full_area is not None:
                self.full_area.queue_draw()

    def on_full_released(self, _gesture, _n_press, _x, _y):
        if self.full_scroll_dragging:
            self.full_scroll_dragging = False
            self.full_scroll_drag_start_y = None

    def _full_control_at(self, x, y):
        for name, rect in self.full_hit_rects.items():
            if self._point_in_rect(x, y, rect):
                return name
        return None

    def _full_panel_at(self, x, y):
        try:
            px, py, pw, ph, _rad = self._full_metrics(*self.full_size)["panel"]
        except Exception:
            return False
        return px <= x <= px + pw and py <= y <= py + ph

    def on_full_pressed(self, _gesture, _n_press, x, y):
        if not self.full_target or self.leaving or self.full_anim < 0.55:
            return
        in_panel = self._full_panel_at(x, y)
        if self.history_open:
            for rect, item_id in self.history_row_rects:
                if self._point_in_rect(x, y, rect):
                    self.select_history(item_id)
                    return
            hit = self._full_control_at(x, y)
            if hit == "back":
                self.full_back()
            elif hit == "stop":
                self.stop_session()
            elif hit == "breadcrumb":
                self.toggle_history()
            elif not in_panel:
                self.full_back()
            return
        hit = self._full_control_at(x, y)
        if hit == "stop":
            self.stop_session()
            return
        if hit == "back":
            self.full_back()
            return
        if hit == "breadcrumb":
            self.toggle_history()
            return
        if hit == "mic":
            self.toggle_pause()
            return
        if hit == "send":
            self.send_typed()
            return
        if hit == "live":
            self.exit_history()
            return
        if self._point_in_rect(x, y, self.full_latest_rect):
            self.full_scroll_user = False
            self._full_dirty = True
            if self.full_area is not None:
                self.full_area.queue_draw()
            return
        if not in_panel:
            self.full_back()
            return
        if (
            self.history_view_id is None
            and self.full_textview is not None
            and self._tv_wanted
        ):
            with contextlib.suppress(Exception):
                self.full_textview.grab_focus()

    def on_full_motion(self, _controller, x, y):
        hover = self._empty_hover()
        if self.full_target:
            hit = self._full_control_at(x, y)
            if hit in hover:
                hover[hit] = True
        hover_scrollbar = (
            self.full_target
            and self.full_scroll_max > 0.0
            and self._point_in_rect(x, y, self._full_scrollbar_hit_rect())
        )
        hover_latest = (
            self.full_target
            and not self.history_open
            and self.history_view_id is None
            and self._point_in_rect(x, y, self.full_latest_rect)
        )
        hover_row = None
        if self.full_target and self.history_open:
            for rect, item_id in self.history_row_rects:
                if self._point_in_rect(x, y, rect):
                    hover_row = item_id
                    break
        if (
            hover != self.full_hover
            or hover_scrollbar != self.full_hover_scrollbar
            or hover_latest != self.full_hover_latest
            or hover_row != self.history_hover
        ):
            self.full_hover = hover
            self.full_hover_scrollbar = hover_scrollbar
            self.full_hover_latest = hover_latest
            self.history_hover = hover_row
            if self.full_area is not None:
                self.full_area.queue_draw()
        pointer = (
            "pointer"
            if (any(hover.values()) or hover_latest or hover_row is not None)
            else "default"
        )
        with contextlib.suppress(Exception):
            self.full_area.set_cursor_from_name(pointer)

    def on_full_leave(self, _controller):
        changed = (
            any(self.full_hover.values())
            or self.full_hover_scrollbar
            or self.full_hover_latest
            or self.history_hover is not None
        )
        self.full_hover = self._empty_hover()
        self.full_hover_scrollbar = False
        self.full_hover_latest = False
        self.history_hover = None
        if changed and self.full_area is not None:
            self.full_area.queue_draw()
        with contextlib.suppress(Exception):
            self.full_area.set_cursor_from_name("default")

    # -- layout ---------------------------------------------------------- #
    def _full_metrics(self, width, height):
        cache_key = (width, height, round(self.composer_height, 1))
        cached = self._full_metrics_cache
        if cached is not None and cached.get("key") == cache_key:
            return cached
        fw, fh = float(width), float(height)
        pw = min(FULL_PANEL_MAX_W, max(280.0, fw - FULL_PANEL_MARGIN * 2.0))
        ph = min(FULL_PANEL_MAX_H, max(360.0, fh - FULL_PANEL_MARGIN * 2.0))
        px = (fw - pw) / 2.0
        py = (fh - ph) / 2.0
        rad = min(FULL_PANEL_RADIUS, pw / 2.0, ph / 2.0)
        top_y = py + 14.0
        top_h = 40.0
        top_cy = top_y + top_h / 2.0
        back_cx = px + 34.0
        stop_cx = px + pw - 34.0
        back_rect = (back_cx - 20.0, top_cy - 20.0, 40.0, 40.0)
        stop_rect = (stop_cx - 20.0, top_cy - 20.0, 40.0, 40.0)
        crumb_w = min(280.0, max(140.0, pw - 2.0 * 60.0 - 16.0))
        crumb_h = 34.0
        crumb_rect = (
            px + (pw - crumb_w) / 2.0,
            top_cy - crumb_h / 2.0,
            crumb_w,
            crumb_h,
        )
        comp_x = px + 14.0
        comp_w = pw - 28.0
        comp_h = max(FULL_COMPOSER_MIN_H, min(FULL_COMPOSER_MAX_H, self.composer_height))
        comp_y = py + ph - 14.0 - comp_h
        send_cx = comp_x + comp_w - 29.0
        mic_cx = comp_x + comp_w - 67.0
        btn_cy = comp_y + comp_h - 26.0
        send_rect = (send_cx - 18.0, btn_cy - 18.0, 36.0, 36.0)
        mic_rect = (mic_cx - 18.0, btn_cy - 18.0, 36.0, 36.0)
        tv_x = comp_x + 46.0
        tv_w = max(60.0, comp_w - 46.0 - 90.0)
        tv_y = comp_y + 13.0
        tv_h = max(22.0, comp_h - 26.0)
        live_w = min(190.0, comp_w)
        live_h = 42.0
        live_x = px + (pw - live_w) / 2.0
        live_y = py + ph - 14.0 - live_h
        live_rect = (live_x, live_y, live_w, live_h)
        sheet_x = px + 12.0
        sheet_y = py + FULL_TOPBAR_H - 2.0
        sheet_w = pw - 24.0
        sheet_h = ph - FULL_TOPBAR_H - 8.0
        chat_top = py + FULL_TOPBAR_H
        m = {
            "key": cache_key,
            "width": width,
            "height": height,
            "panel": (px, py, pw, ph, rad),
            "px": px,
            "py": py,
            "pw": pw,
            "ph": ph,
            "radius": rad,
            "back_rect": back_rect,
            "stop_rect": stop_rect,
            "crumb_rect": crumb_rect,
            "composer": (comp_x, comp_y, comp_w, comp_h),
            "send_rect": send_rect,
            "mic_rect": mic_rect,
            "live_rect": live_rect,
            "comp_x": comp_x,
            "comp_y": comp_y,
            "comp_w": comp_w,
            "comp_h": comp_h,
            "tv_x": tv_x,
            "tv_y": tv_y,
            "tv_w": tv_w,
            "tv_h": tv_h,
            "sheet_rect": (sheet_x, sheet_y, sheet_w, sheet_h),
            "chat_top": chat_top,
            "chat_bottom_live": max(chat_top + 60.0, comp_y - 10.0),
            "chat_bottom_history": max(chat_top + 60.0, live_y - 10.0),
        }
        self._full_metrics_cache = m
        return m

    def _panel_colors(self):
        pal = self.palette
        accent = pal["accent"]
        gold = pal["yellow"]
        magenta = pal["magenta"]
        cyan = pal["cyan"]
        cyan_hi = pal["cyan_hi"]
        fg = pal["fg"]
        light = pal["is_light"]
        if light:
            panel_top = mix(pal["bg"], (255, 255, 255), 0.58)
            panel_top = mix(panel_top, accent, 0.035)
            panel_bottom = mix(pal["bg"], (255, 255, 255), 0.44)
            panel = mix(panel_top, panel_bottom, 0.5)
            sheet = mix(panel, (255, 255, 255), 0.48)
            field = mix(panel, (255, 255, 255), 0.58)
            bubble = mix(panel, accent, 0.22)
            bubble_hi = mix(bubble, magenta, 0.18)
            text = pal["fg_base"]
            if luminance(text) > 0.5:
                text = (28, 22, 20)
            text = mix(text, (0, 0, 0), 0.12)
            muted = mix(text, panel, 0.42)
            subtle = mix(text, panel, 0.60)
            hover = mix(panel, accent, 0.08)
            hairline = mix(panel, text, 0.14)
            border = mix(hairline, accent, 0.18)
            scrim = (24, 16, 14)
            wash = 0.55
        else:
            # Freedive's poster palette: a warm plum ink with coral, gold,
            # magenta and teal light, so the chat feels like the same print
            # as the expanded card.
            ink = mix(pal["bg_deep"], (8, 6, 12), 0.45)
            panel_top = mix(mix(ink, pal["bg"], 0.58), accent, 0.075)
            panel_top = mix(panel_top, magenta, 0.035)
            panel_bottom = mix(ink, (5, 4, 9), 0.30)
            panel = mix(panel_top, panel_bottom, 0.52)
            sheet = mix(mix(panel, ink, 0.25), accent, 0.035)
            field = mix(panel, fg, 0.075)
            bubble = mix(panel, accent, 0.25)
            bubble_hi = mix(bubble, magenta, 0.22)
            text = mix(fg, (255, 248, 240), 0.28)
            muted = mix(mix(fg, accent, 0.06), panel, 0.48)
            subtle = mix(fg, panel, 0.64)
            hover = mix(panel, fg, 0.085)
            hairline = mix(panel, fg, 0.15)
            border = mix(hairline, accent, 0.22)
            scrim = (7, 5, 11)
            wash = 1.0
        return {
            "light": light,
            "panel": panel,
            "panel_top": panel_top,
            "panel_bottom": panel_bottom,
            "sheet": sheet,
            "field": field,
            "bubble": bubble,
            "bubble_hi": bubble_hi,
            "text": text,
            "muted": muted,
            "subtle": subtle,
            "hover": hover,
            "hairline": hairline,
            "border": border,
            "scrim": scrim,
            "accent": accent,
            "gold": gold,
            "magenta": magenta,
            "cyan": cyan,
            "cyan_hi": cyan_hi,
            "wash": wash,
            "red": pal["red"],
        }

    def _paint_panel_sun(self, cr, rx, ry, rw, rh, pc, alpha):
        """Half-set retro sun peeking in from the right edge, voice-reactive."""
        if alpha <= 0.001:
            return
        gold = pc["gold"]
        accent = pc["accent"]
        magenta = pc["magenta"]
        light = pc["light"]
        ink = (
            mix(pc["panel"], pc["text"], 0.30)
            if light
            else mix(pc["panel"], (6, 4, 10), 0.55)
        )
        energy = max(
            0.0, min(1.0, max(float(self.disp_mic), float(self.disp_out)))
        )
        art_e = energy ** 0.6
        beat = 0.5 + 0.5 * math.sin(self.t * (2.6 + 2.4 * art_e))
        pulse = 0.35 + 0.65 * beat
        base_r = min(rw * 0.30, rh * 0.165)
        sun_r = base_r * (1.0 + 0.075 * art_e * (0.55 + 0.45 * pulse))
        sx = rx + rw
        sy = ry + rh * 0.58
        a = alpha * (0.70 if light else 1.0)

        halo_r = sun_r * (2.15 + 0.55 * art_e)
        halo = cairo.RadialGradient(sx, sy, sun_r * 0.30, sx, sy, halo_r)
        halo_c0 = mix(gold, (255, 252, 240), 0.18 + 0.18 * art_e)
        halo_c1 = mix(mix(accent, gold, 0.20), self.cur_color, 0.45 * art_e)
        grad_stop(halo, 0.0, halo_c0, (0.22 + 0.26 * art_e) * a)
        grad_stop(halo, 0.46, halo_c1, (0.09 + 0.22 * art_e) * a)
        grad_stop(halo, 1.0, self.cur_color, 0.0)
        cr.set_source(halo)
        cr.rectangle(rx, ry, rw, rh)
        cr.fill()

        sun = cairo.RadialGradient(
            sx - sun_r * 0.32,
            sy - sun_r * 0.38,
            sun_r * 0.06,
            sx,
            sy,
            sun_r * 1.12,
        )
        c0 = mix(mix(gold, (255, 250, 235), 0.38), (255, 253, 244), 0.32 * art_e * pulse)
        c1 = mix(mix(gold, accent, 0.50), (255, 236, 214), 0.16 * art_e)
        c2 = mix(mix(accent, magenta, 0.38), self.cur_color, 0.30 * art_e)
        body_a = (0.70 + 0.18 * art_e) * a
        grad_stop(sun, 0.0, c0, 0.99 * body_a)
        grad_stop(sun, 0.40, c1, 0.985 * body_a)
        grad_stop(sun, 0.78, c2, 0.97 * body_a)
        grad_stop(sun, 1.0, mix(magenta, ink, 0.25), 0.94 * body_a)
        cr.save()
        cr.rectangle(rx, ry, rw, rh)
        cr.clip()
        cr.arc(sx, sy, sun_r, 0.0, 2.0 * math.pi)
        cr.set_source(sun)
        cr.fill_preserve()
        cr.clip()
        for frac, thick in (
            (0.14, 0.040),
            (0.33, 0.058),
            (0.52, 0.080),
            (0.71, 0.108),
            (0.88, 0.140),
        ):
            cr.rectangle(
                sx - sun_r - 2.0,
                sy + sun_r * frac,
                sun_r * 2.0 + 4.0,
                max(1.4, sun_r * thick),
            )
            rgba(cr, ink, (0.78 if light else 0.95) * min(1.0, a + 0.08))
            cr.fill()
        cr.restore()

        ring_c = mix(mix(gold, (255, 250, 235), 0.30), self.cur_color, 0.40 * art_e)
        cr.save()
        cr.translate(sx, sy - sun_r * 0.03)
        cr.rotate(-0.34)
        cr.scale(1.64, 0.45)
        cr.arc(0.0, 0.0, sun_r + 6.0 + 4.0 * art_e, 0.0, 2.0 * math.pi)
        rgba(cr, ring_c, (0.30 + 0.36 * art_e) * a)
        cr.set_line_width(1.2 + 0.5 * art_e)
        cr.stroke()
        cr.restore()

        if art_e > 0.012:
            ripple_c = mix(self.cur_color, (255, 250, 240), 0.30)
            for k in range(3):
                phase = (self.ripple_phase * 0.62 + k / 3.0) % 1.0
                rr = sun_r * (1.12 + 1.25 * phase + 0.16 * art_e)
                fade = ((1.0 - phase) ** 1.7) * (0.05 + 0.48 * art_e) * a
                if fade <= 0.004:
                    continue
                cr.save()
                cr.translate(sx, sy - sun_r * 0.03)
                cr.rotate(-0.34)
                cr.scale(1.64, 0.45)
                cr.arc(0.0, 0.0, rr, 0.0, 2.0 * math.pi)
                rgba(cr, ripple_c, fade)
                cr.set_line_width(0.8 + 1.1 * art_e)
                cr.stroke()
                cr.restore()

    def _history_item(self, item_id):
        for item in self.history_items:
            if item["id"] == item_id:
                return item
        return None

    def _live_preview(self):
        for turn in reversed(self.turns):
            if turn["role"] == "user":
                text = " ".join(turn["text"].split())
                return text[:84]
        if self.turns:
            text = " ".join(self.turns[-1]["text"].split())
            return text[:84]
        return "No messages yet"

    # -- conversation layout (cached per turn snapshot) ------------------ #
    def _conversation_model(self, cr, m, turns, key_suffix, live):
        width, height = m["width"], m["height"]
        key = (
            key_suffix,
            round(float(width), 1),
            round(float(height), 1),
            self._turns_version if live else 0,
        )
        cached = self._full_model_cache
        if cached.get("key") == key:
            return cached
        px, py, pw, ph, _rad = m["panel"]
        content_x = px + 22.0
        content_w = pw - 44.0
        bubble_max_inner = max(80.0, content_w * 0.76 - 28.0)
        blocks = []
        y = 0.0
        prev_role = None
        for idx, turn in enumerate(turns):
            role = turn["role"]
            text = turn["text"]
            if not text:
                continue
            is_user = role == "user"
            if prev_role is not None:
                if is_user:
                    y += 18.0 if prev_role == "user" else 20.0
                else:
                    y += 6.0 if prev_role == "gemini" else 12.0
            if is_user:
                nat = make_layout(cr, text, UI_FONT, 15.5, Pango.Weight.NORMAL)
                nat_w, _nh = nat.get_pixel_size()
                inner_w = max(40.0, min(bubble_max_inner, float(nat_w)))
                body = make_layout(
                    cr,
                    text,
                    UI_FONT,
                    15.5,
                    Pango.Weight.NORMAL,
                    width=inner_w,
                    wrap=True,
                )
                body.set_spacing(int(2.0 * Pango.SCALE))
                _bw, body_h = body.get_pixel_size()
                bubble_w = inner_w + 28.0
                bubble_h = body_h + 20.0
                bubble_x = px + pw - 18.0 - bubble_w
                bubble_y = y
                blocks.append(
                    {
                        "role": role,
                        "text": text,
                        "is_user": True,
                        "layout": body,
                        "x": bubble_x + 14.0,
                        "y": bubble_y + 10.0,
                        "w": inner_w,
                        "h": body_h,
                        "bubble": (bubble_x, bubble_y, bubble_w, bubble_h),
                        "top": y,
                        "bottom": bubble_y + bubble_h,
                        "index": idx,
                    }
                )
                y = bubble_y + bubble_h
            else:
                body = make_layout(
                    cr,
                    text,
                    UI_FONT,
                    15.5,
                    Pango.Weight.NORMAL,
                    width=content_w,
                    wrap=True,
                )
                body.set_spacing(int(3.0 * Pango.SCALE))
                _bw, body_h = body.get_pixel_size()
                blocks.append(
                    {
                        "role": role,
                        "text": text,
                        "is_user": False,
                        "layout": body,
                        "x": content_x,
                        "y": y,
                        "w": content_w,
                        "h": body_h,
                        "top": y,
                        "bottom": y + body_h,
                        "index": idx,
                    }
                )
                y += body_h
            prev_role = role
        model = {
            "key": key,
            "blocks": blocks,
            "content_h": y,
            "content_x": content_x,
            "content_w": content_w,
            "ai_w": content_w,
            "user_w": bubble_max_inner,
        }
        self._full_model_cache = model
        return model

    # -- small vector glyphs --------------------------------------------- #
    def _paint_icon_button(self, cr, rect, pc, hovered, icon, danger=False):
        x, y, w, h = rect
        cx = x + w / 2.0
        cy = y + h / 2.0
        if hovered:
            if danger:
                rgba(cr, mix(pc["red"], pc["panel"], 0.72), 0.95)
            else:
                rgba(cr, pc["hover"], 0.95)
            cr.arc(cx, cy, 18.0, 0.0, 2.0 * math.pi)
            cr.fill()
        col = pc["red"] if (danger and hovered) else pc["text"]
        rgba(cr, col, 0.98 if hovered else 0.88)
        cr.set_line_width(1.9)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        if icon in ("down", "left"):
            if icon == "down":
                cr.move_to(cx - 5.0, cy - 2.3)
                cr.line_to(cx, cy + 2.8)
                cr.line_to(cx + 5.0, cy - 2.3)
            else:
                cr.move_to(cx + 2.4, cy - 5.0)
                cr.line_to(cx - 2.8, cy)
                cr.line_to(cx + 2.4, cy + 5.0)
            cr.stroke()
        elif icon == "stop":
            if danger and hovered:
                cr.arc(cx, cy, 5.0, 0.0, 2.0 * math.pi)
                cr.fill()
                rgba(cr, (255, 250, 244), 0.96)
                rounded_rect(cr, cx - 2.6, cy - 2.6, 5.2, 5.2, 1.2)
                cr.fill()
            else:
                rounded_rect(cr, cx - 4.2, cy - 4.2, 8.4, 8.4, 2.0)
                cr.fill()

    def _paint_mic_icon(self, cr, cx, cy, color, muted=False):
        rgba(cr, color, 0.94)
        rounded_rect(cr, cx - 2.6, cy - 7.2, 5.2, 9.4, 2.6)
        cr.fill()
        cr.set_line_width(1.7)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.arc(cx, cy - 1.6, 5.4, 0.12 * math.pi, 0.88 * math.pi)
        cr.stroke()
        cr.move_to(cx, cy + 4.4)
        cr.line_to(cx, cy + 7.0)
        cr.move_to(cx - 3.2, cy + 7.0)
        cr.line_to(cx + 3.2, cy + 7.0)
        cr.stroke()
        if muted:
            rgba(cr, color, 0.96)
            cr.set_line_width(1.9)
            cr.move_to(cx - 7.4, cy + 7.4)
            cr.line_to(cx + 7.4, cy - 7.4)
            cr.stroke()

    # -- top bar ---------------------------------------------------------- #
    def _status_label(self):
        kind = self.state_kind
        if kind == "working":
            if self.tool:
                return self.tool.replace("_", " ").strip().title()
            return "Working"
        return {
            "paused": "Paused",
            "connecting": "Connecting",
            "ended": "Ended",
            "hearing": "Hearing you",
            "speaking": "Speaking",
            "listening": "Listening",
        }.get(kind, "Listening")

    def _paint_full_topbar(self, cr, m, pc):
        pal = self.palette
        bx, by, bw, bh = m["crumb_rect"]
        in_history = self.history_open
        in_past = self.history_view_id is not None
        back_icon = "down" if (not in_history and not in_past) else "left"
        self._paint_icon_button(
            cr,
            m["back_rect"],
            pc,
            self.full_hover.get("back", False),
            back_icon,
        )
        self._paint_icon_button(
            cr,
            m["stop_rect"],
            pc,
            self.full_hover.get("stop", False),
            "stop",
            danger=True,
        )

        crumb_hover = self.full_hover.get("breadcrumb", False)
        rounded_rect(cr, bx, by, bw, bh, bh / 2.0)
        rgba(cr, pc["hover"] if crumb_hover else pc["field"], 0.96)
        cr.fill_preserve()
        rgba(cr, pc["hairline"], 0.95)
        cr.set_line_width(1.0)
        cr.stroke()

        if in_history:
            label = "History"
            suffix = ""
            dot_col = pc["muted"]
        elif in_past:
            item = self._history_item(self.history_view_id)
            label = item["title"] if item else "Earlier session"
            suffix = ""
            dot_col = pal["accent"]
        else:
            label = "Freedive"
            suffix = self._status_label()
            dot_col = self.cur_color
        dot_x = bx + 15.0
        dot_y = by + bh / 2.0
        rgba(cr, dot_col, 0.96)
        cr.arc(dot_x, dot_y, 3.1, 0.0, 2.0 * math.pi)
        cr.fill()

        avail = max(40.0, bw - 58.0)
        start_x = bx + 26.0
        if suffix:
            l1 = make_layout(cr, label, UI_FONT, 13.5, Pango.Weight.SEMIBOLD)
            l2 = make_layout(cr, "  ·  " + suffix, UI_FONT, 13.5, Pango.Weight.NORMAL)
            w1, h1 = l1.get_pixel_size()
            w2, h2 = l2.get_pixel_size()
            total = float(w1 + w2)
            if total <= avail:
                sx = max(start_x, min(bx + bw - 26.0 - total, bx + (bw - total) / 2.0))
                ty = by + (bh - h1) / 2.0 + 0.5
                self.draw_text(cr, l1, sx, ty, pc["text"], 0.96)
                self.draw_text(cr, l2, sx + w1, ty, pc["muted"], 0.92)
            else:
                combo = make_layout(
                    cr,
                    label + " · " + suffix,
                    UI_FONT,
                    13.5,
                    Pango.Weight.SEMIBOLD,
                    width=avail,
                    wrap=False,
                    ellipsize=Pango.EllipsizeMode.END,
                )
                _cw, ch = combo.get_pixel_size()
                self.draw_text(
                    cr, combo, start_x, by + (bh - ch) / 2.0 + 0.5, pc["text"], 0.95
                )
        else:
            t_layout = make_layout(
                cr,
                label,
                UI_FONT,
                13.5,
                Pango.Weight.SEMIBOLD,
                width=avail,
                wrap=False,
                ellipsize=Pango.EllipsizeMode.END,
            )
            _tw, th = t_layout.get_pixel_size()
            self.draw_text(
                cr,
                t_layout,
                start_x,
                by + (bh - th) / 2.0 + 0.5,
                pc["text"],
                0.96,
            )
        # small chevron at the right of the pill
        chx = bx + bw - 14.5
        chy = by + bh / 2.0
        rgba(cr, pc["muted"], 0.9)
        cr.set_line_width(1.5)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        if in_history:
            cr.move_to(chx - 3.0, chy + 1.8)
            cr.line_to(chx, chy - 1.6)
            cr.line_to(chx + 3.0, chy + 1.8)
        else:
            cr.move_to(chx - 3.0, chy - 1.8)
            cr.line_to(chx, chy + 1.6)
            cr.line_to(chx + 3.0, chy - 1.8)
        cr.stroke()

    # -- composer --------------------------------------------------------- #
    def _paint_composer(self, cr, m, pc):
        pal = self.palette
        x, y, w, h = m["composer"]
        rad = min(26.0, h / 2.0)
        focused = self._tv_focused
        rounded_rect(cr, x, y, w, h, rad)
        grad = cairo.LinearGradient(0.0, y, 0.0, y + h)
        grad_stop(grad, 0.0, mix(pc["field"], pc["text"], 0.035), 0.97)
        grad_stop(grad, 1.0, pc["field"], 0.97)
        cr.set_source(grad)
        cr.fill_preserve()
        border_col = mix(pc["border"], pal["accent"], 0.55 if focused else 0.0)
        rgba(cr, border_col, 0.95)
        cr.set_line_width(1.0)
        cr.stroke()

        cy = y + h - 26.0
        dx = x + 25.0
        dot_col = self.cur_color
        rgba(cr, dot_col, 0.16)
        cr.arc(dx, cy, 8.0, 0.0, 2.0 * math.pi)
        cr.fill()
        rgba(cr, dot_col, 0.95)
        cr.arc(dx, cy, 3.5, 0.0, 2.0 * math.pi)
        cr.fill()

        buffer = self.full_textview.get_buffer() if self.full_textview is not None else None
        has_text = bool(buffer is not None and buffer.get_char_count() > 0)
        if not has_text:
            if self.paused:
                placeholder = "Paused"
            elif self.state == "connecting":
                placeholder = "Connecting…"
            elif self.state == "ended":
                placeholder = "Session ended"
            else:
                placeholder = "Message Freedive"
            pl = make_layout(cr, placeholder, UI_FONT, 15.0, Pango.Weight.NORMAL)
            _pw, phh = pl.get_pixel_size()
            inner_h = max(22.0, h - 26.0)
            self.draw_text(
                cr,
                pl,
                m["tv_x"] + 0.5,
                y + 13.0 + (inner_h - phh) / 2.0,
                pc["subtle"],
                0.92,
            )

        # mic / pause-resume button
        mcx = m["mic_rect"][0] + m["mic_rect"][2] / 2.0
        mcy = m["mic_rect"][1] + m["mic_rect"][3] / 2.0
        if self.full_hover.get("mic", False):
            rgba(cr, pc["hover"], 0.95)
            cr.arc(mcx, mcy, 18.0, 0.0, 2.0 * math.pi)
            cr.fill()
        mic_col = pal["accent"] if self.paused else pc["text"]
        self._paint_mic_icon(cr, mcx, mcy, mic_col, muted=self.paused)

        # send button
        scx = m["send_rect"][0] + m["send_rect"][2] / 2.0
        scy = m["send_rect"][1] + m["send_rect"][3] / 2.0
        enabled = has_text and self.state != "ended"
        hovered = self.full_hover.get("send", False)
        if enabled:
            fill = pal["accent"]
            if hovered:
                fill = mix(fill, (255, 255, 255), 0.14)
            rgba(cr, fill, 0.98)
        else:
            rgba(cr, mix(pc["hairline"], pc["panel"], 0.35), 0.72)
        cr.arc(scx, scy, 16.0, 0.0, 2.0 * math.pi)
        cr.fill()
        if enabled:
            arrow_col = (255, 250, 244) if luminance(fill) < 0.62 else (24, 20, 22)
        else:
            arrow_col = pc["subtle"]
        rgba(cr, arrow_col, 0.98 if enabled else 0.7)
        cr.set_line_width(2.0)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.move_to(scx, scy + 4.8)
        cr.line_to(scx, scy - 4.4)
        cr.move_to(scx - 4.4, scy - 0.2)
        cr.line_to(scx, scy - 4.7)
        cr.line_to(scx + 4.4, scy - 0.2)
        cr.stroke()

    def _paint_live_button(self, cr, m, pc):
        x, y, w, h = m["live_rect"]
        hovered = self.full_hover.get("live", False)
        rounded_rect(cr, x, y, w, h, h / 2.0)
        rgba(cr, pc["hover"] if hovered else pc["field"], 0.96)
        cr.fill_preserve()
        rgba(cr, pc["hairline"], 0.95)
        cr.set_line_width(1.0)
        cr.stroke()
        label = make_layout(cr, "Back to live", UI_FONT, 13.5, Pango.Weight.SEMIBOLD)
        lw, lh = label.get_pixel_size()
        total = lw + 19.0
        lx = x + (w - total) / 2.0
        cy = y + h / 2.0
        rgba(cr, pc["text"], 0.92)
        cr.set_line_width(1.7)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        ax = lx + 4.0
        cr.move_to(ax + 3.5, cy)
        cr.line_to(ax - 2.6, cy)
        cr.move_to(ax - 0.2, cy - 3.0)
        cr.line_to(ax - 3.2, cy)
        cr.line_to(ax - 0.2, cy + 3.0)
        cr.stroke()
        self.draw_text(cr, label, lx + 19.0, y + (h - lh) / 2.0, pc["text"], 0.96)

    # -- chat ------------------------------------------------------------- #
    def _paint_scrollbar(self, cr, pc):
        if not self.full_scroll_track_rect or not self.full_scroll_thumb_rect:
            return
        tx, ty, tw, th = self.full_scroll_track_rect
        _tx, thy, _tw, thh = self.full_scroll_thumb_rect
        active = self.full_hover_scrollbar or self.full_scroll_dragging
        rounded_rect(cr, tx, ty, tw, th, tw / 2.0)
        rgba(cr, pc["hairline"], 0.22 if active else 0.10)
        cr.fill()
        rounded_rect(cr, tx, thy, tw, thh, tw / 2.0)
        rgba(cr, pc["muted"], 0.55 if active else 0.30)
        cr.fill()

    def _paint_chat(self, cr, m, pc, turns, past):
        px, py, pw, ph, _rad = m["panel"]
        view_top = m["chat_top"] + 2.0
        view_bottom = m["chat_bottom_history"] if past else m["chat_bottom_live"]
        view_h = max(40.0, view_bottom - view_top)
        view_x = px + 8.0
        view_w = pw - 16.0
        self.full_view_rect = (view_x, view_top, view_w, view_h)
        key_suffix = ("hist", self.history_view_id) if past else ("live",)
        model = self._conversation_model(cr, m, turns, key_suffix, live=not past)
        blocks = model["blocks"]
        content_h = model["content_h"]
        pad_top = 8.0
        pad_bottom = 10.0
        avail_h = max(20.0, view_h - pad_top - pad_bottom)
        scroll_max = max(0.0, content_h - avail_h)
        self.full_scroll_max = scroll_max
        self._full_scroll_animating = False
        if self.full_needs_scroll_bottom:
            self.full_scroll = scroll_max
            self.full_scroll_user = False
            self.full_needs_scroll_bottom = False
        if scroll_max > 0.0:
            if self.full_scroll_user and not self.full_scroll_dragging:
                if self.full_scroll >= scroll_max - 0.5:
                    self.full_scroll_user = False
            if not past and not self.full_scroll_user and not self.full_scroll_dragging:
                target = scroll_max
                if abs(target - self.full_scroll) > 0.08:
                    self.full_scroll += (target - self.full_scroll) * (
                        1.0 - math.exp(-self._dt * 9.0)
                    )
                    if abs(target - self.full_scroll) < 0.08:
                        self.full_scroll = target
                    else:
                        self._full_scroll_animating = True
                else:
                    self.full_scroll = target
            self.full_scroll = max(0.0, min(scroll_max, self.full_scroll))
        else:
            self.full_scroll = 0.0
            self.full_scroll_user = False

        self.full_scroll_track_rect = None
        self.full_scroll_thumb_rect = None
        if scroll_max > 0.0:
            track_x = px + pw - 9.0 - FULL_SCROLLBAR_W
            track_y = view_top + 4.0
            track_h = max(24.0, view_h - 8.0)
            ratio = min(1.0, avail_h / max(avail_h, content_h))
            thumb_h = min(track_h, max(FULL_SCROLLBAR_MIN_THUMB, track_h * ratio))
            travel = max(0.0, track_h - thumb_h)
            thumb_y = track_y + (
                (self.full_scroll / scroll_max) * travel if scroll_max > 0 else 0.0
            )
            self.full_scroll_track_rect = (track_x, track_y, FULL_SCROLLBAR_W, track_h)
            self.full_scroll_thumb_rect = (track_x, thumb_y, FULL_SCROLLBAR_W, thumb_h)

        origin_y = view_top + pad_top - self.full_scroll
        cr.save()
        cr.rectangle(view_x, view_top, view_w, view_h)
        cr.clip()
        if not blocks:
            if not past:
                cx = px + pw / 2.0
                ey = view_top + view_h * 0.36
                for i in range(4):
                    rgba(cr, self.cur_color, 0.26 + 0.14 * i)
                    cr.arc(cx - 13.5 + i * 9.0, ey, 2.3, 0.0, 2.0 * math.pi)
                    cr.fill()
                title = make_layout(
                    cr, "Ask anything.", UI_FONT, 16.0, Pango.Weight.MEDIUM
                )
                tw, th = title.get_pixel_size()
                self.draw_text(
                    cr, title, cx - tw / 2.0, ey + 20.0, pc["muted"], 0.94
                )
        active_index = -1
        active_anim = None
        if not past and blocks and self.turns:
            last_block = blocks[-1]
            last_turn = self.turns[-1]
            if last_block["text"] == last_turn["text"]:
                if last_block["is_user"] and last_turn["role"] == "user":
                    active_index = len(blocks) - 1
                    active_anim = self.user_anim
                elif (not last_block["is_user"]) and last_turn["role"] == "gemini":
                    active_index = len(blocks) - 1
                    active_anim = self.gemini_anim
        for bi, block in enumerate(blocks):
            top_y = origin_y + block["top"]
            bottom_y = origin_y + block["bottom"]
            if bottom_y < view_top - 24.0 or top_y > view_top + view_h + 24.0:
                continue
            text = block["text"]
            idx = len(text)
            streaming = False
            if bi == active_index and active_anim is not None:
                idx = max(0, min(len(text), int(active_anim)))
                streaming = idx < len(text)
            if idx <= 0:
                continue
            if block["is_user"]:
                bx, by, bw, bh = block["bubble"]
                by += origin_y
                rounded_rect(cr, bx, by, bw, bh, 20.0)
                bg_grad = cairo.LinearGradient(bx, by, bx + bw, by + bh)
                grad_stop(bg_grad, 0.0, pc["bubble"], 0.97)
                grad_stop(bg_grad, 1.0, pc["bubble_hi"], 0.97)
                cr.set_source(bg_grad)
                cr.fill()
                rounded_rect(cr, bx + 0.5, by + 0.5, bw - 1.0, bh - 1.0, 19.5)
                rgba(cr, mix(pc["border"], pc["gold"], 0.20), 0.62)
                cr.set_line_width(1.0)
                cr.stroke()
                body_x = bx + 14.0
                body_y = by + 10.0
                body_fg = pc["text"]
            else:
                body_x = block["x"]
                body_y = origin_y + block["y"]
                body_fg = pc["text"]
            if streaming:
                byte_idx = len(text[:idx].encode("utf-8"))
                pos = block["layout"].index_to_pos(byte_idx)
                caret_x = pos.x / Pango.SCALE
                caret_y = pos.y / Pango.SCALE
                caret_h = (pos.height / Pango.SCALE) or 20.0
                cr.save()
                # Reveal every finished line in full, then the current line
                # only up to the caret. Both rectangles must be in one clip
                # path: consecutive clip() calls intersect and hide the text.
                if caret_y > 0.5:
                    cr.rectangle(
                        body_x - 2.0, body_y - 2.0, block["w"] + 4.0, caret_y + 2.0
                    )
                if caret_x > 0.2:
                    cr.rectangle(
                        body_x, body_y + caret_y, caret_x + 0.8, caret_h + 2.0
                    )
                cr.clip()
                self.draw_text(cr, block["layout"], body_x, body_y, body_fg, 0.98)
                cr.restore()
                if math.sin(self.t * 7.0) > -0.25:
                    rgba(cr, self.palette["accent"], 0.92)
                    rounded_rect(
                        cr, body_x + caret_x, body_y + caret_y, 2.0, caret_h, 1.0
                    )
                    cr.fill()
            else:
                self.draw_text(cr, block["layout"], body_x, body_y, body_fg, 0.98)
        cr.restore()

        # jump-to-latest pill when the reader scrolled up
        self.full_latest_rect = None
        if not past and scroll_max > 0.0 and self.full_scroll_user:
            l_layout = make_layout(
                cr, "Latest", UI_FONT, 12.5, Pango.Weight.SEMIBOLD
            )
            lw, lh = l_layout.get_pixel_size()
            pill_w = lw + 36.0
            pill_h = 30.0
            lx = px + pw - 20.0 - pill_w
            ly = view_bottom - 8.0 - pill_h
            self.full_latest_rect = (lx, ly, pill_w, pill_h)
            hovered = self.full_hover_latest
            rounded_rect(cr, lx, ly, pill_w, pill_h, pill_h / 2.0)
            rgba(cr, pc["sheet"], 0.97 if hovered else 0.92)
            cr.fill_preserve()
            rgba(cr, pc["hairline"], 0.95)
            cr.set_line_width(1.0)
            cr.stroke()
            col = pc["text"]
            ax = lx + 14.0
            ay = ly + pill_h / 2.0
            rgba(cr, col, 0.94)
            cr.set_line_width(1.6)
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.set_line_join(cairo.LINE_JOIN_ROUND)
            cr.move_to(ax - 3.2, ay - 1.8)
            cr.line_to(ax, ay + 1.6)
            cr.line_to(ax + 3.2, ay - 1.8)
            cr.stroke()
            self.draw_text(
                cr, l_layout, lx + 23.0, ly + (pill_h - lh) / 2.0, col, 0.95
            )
        self._paint_scrollbar(cr, pc)

    # -- history sheet ---------------------------------------------------- #
    def _paint_history_sheet(self, cr, m, pc):
        sx, sy, sw, sh = m["sheet_rect"]
        anim = ease_out_cubic(self.history_anim)
        alpha = max(0.0, min(1.0, self.history_anim))
        if alpha <= 0.001:
            self.history_row_rects = []
            self.full_scroll_track_rect = None
            self.full_scroll_thumb_rect = None
            return
        cr.save()
        cr.translate(0.0, (1.0 - anim) * 18.0)
        rounded_rect(cr, sx, sy, sw, sh, 24.0)
        g = cairo.LinearGradient(0.0, sy, 0.0, sy + sh)
        grad_stop(g, 0.0, pc["sheet"], 0.985 * alpha)
        grad_stop(g, 1.0, mix(pc["sheet"], pc["panel"], 0.35), 0.985 * alpha)
        cr.set_source(g)
        cr.fill_preserve()
        rgba(cr, pc["hairline"], 0.9 * alpha)
        cr.set_line_width(1.0)
        cr.stroke()
        list_top = sy + 14.0
        list_bottom = sy + sh - 10.0
        list_h = max(40.0, list_bottom - list_top)
        row_h = 62.0
        row_gap = 4.0
        rows = [("__live__", "Live session", self._live_preview(), True)]
        for item in self.history_items:
            rows.append((item["id"], item["title"], item["preview"], False))
        total_h = len(rows) * row_h + max(0, len(rows) - 1) * row_gap
        extra_hint = 0.0
        if not self.history_items:
            extra_hint = 34.0
            total_h += extra_hint
        scroll_max = max(0.0, total_h - list_h)
        self.full_scroll_max = scroll_max
        if scroll_max <= 0.0:
            self.full_scroll = 0.0
        else:
            self.full_scroll = max(0.0, min(scroll_max, self.full_scroll))
        self.full_view_rect = (sx + 8.0, list_top, sw - 16.0, list_h)
        origin_y = list_top - self.full_scroll
        self.history_row_rects = []
        cr.save()
        cr.rectangle(sx + 4.0, list_top, sw - 8.0, list_h)
        cr.clip()
        y = origin_y
        for item_id, title, preview, is_live in rows:
            if y + row_h >= list_top - 4.0 and y <= list_top + list_h + 4.0:
                rect = (sx + 10.0, y, sw - 20.0, row_h)
                hovered = self.history_hover == item_id
                if hovered:
                    rounded_rect(cr, rect[0], rect[1], rect[2], rect[3], 16.0)
                    rgba(cr, pc["hover"], 0.85 * alpha)
                    cr.fill()
                dot_col = pc["accent"] if is_live else pc["subtle"]
                rgba(cr, dot_col, (0.95 if is_live else 0.5) * alpha)
                cr.arc(
                    sx + 28.0,
                    y + row_h / 2.0 - 6.0,
                    3.5 if is_live else 2.4,
                    0.0,
                    2.0 * math.pi,
                )
                cr.fill()
                avail_w = sw - 20.0 - 44.0 - 14.0
                t_layout = make_layout(
                    cr,
                    title,
                    UI_FONT,
                    14.5,
                    Pango.Weight.SEMIBOLD if is_live else Pango.Weight.MEDIUM,
                    width=avail_w,
                    wrap=False,
                    ellipsize=Pango.EllipsizeMode.END,
                )
                self.draw_text(
                    cr, t_layout, sx + 42.0, y + 11.0, pc["text"], 0.96 * alpha
                )
                p_layout = make_layout(
                    cr,
                    preview or "No messages yet",
                    UI_FONT,
                    12.5,
                    Pango.Weight.NORMAL,
                    width=avail_w,
                    wrap=False,
                    ellipsize=Pango.EllipsizeMode.END,
                )
                self.draw_text(
                    cr, p_layout, sx + 42.0, y + 31.0, pc["muted"], 0.86 * alpha
                )
                if self.history_view_id == item_id and not is_live:
                    rgba(cr, pc["accent"], 0.95 * alpha)
                    cr.arc(sx + sw - 24.0, y + row_h / 2.0, 2.8, 0.0, 2.0 * math.pi)
                    cr.fill()
                self.history_row_rects.append((rect, item_id))
            y += row_h + row_gap
        if not self.history_items:
            hint = make_layout(
                cr,
                "Earlier sessions will show up here.",
                UI_FONT,
                12.5,
                Pango.Weight.NORMAL,
            )
            self.draw_text(
                cr,
                hint,
                sx + 42.0,
                origin_y + row_h + row_gap + 8.0,
                pc["subtle"],
                0.85 * alpha,
            )
        cr.restore()
        self.full_scroll_track_rect = None
        self.full_scroll_thumb_rect = None
        if scroll_max > 0.0:
            track_x = sx + sw - 11.0 - FULL_SCROLLBAR_W
            track_y = list_top + 2.0
            track_h = max(24.0, list_h - 4.0)
            ratio = min(1.0, list_h / max(list_h, total_h))
            thumb_h = min(track_h, max(FULL_SCROLLBAR_MIN_THUMB, track_h * ratio))
            travel = max(0.0, track_h - thumb_h)
            thumb_y = track_y + (self.full_scroll / scroll_max) * travel
            self.full_scroll_track_rect = (track_x, track_y, FULL_SCROLLBAR_W, track_h)
            self.full_scroll_thumb_rect = (track_x, thumb_y, FULL_SCROLLBAR_W, thumb_h)
            self._paint_scrollbar(cr, pc)
        cr.restore()

    # -- panel content ---------------------------------------------------- #
    def paint_full_content(self, cr, width, height, m, content_alpha):
        pc = self._panel_colors()
        self.full_latest_rect = None
        self.history_row_rects = []
        self.full_scroll_track_rect = None
        self.full_scroll_thumb_rect = None
        controls = {
            "back": m["back_rect"],
            "stop": m["stop_rect"],
            "breadcrumb": m["crumb_rect"],
        }
        if self.history_open:
            self._full_scroll_animating = False
            self._paint_history_sheet(cr, m, pc)
        elif self.history_view_id is not None:
            controls["live"] = m["live_rect"]
            item = self._history_item(self.history_view_id)
            turns = item["turns"] if item else []
            self._paint_chat(cr, m, pc, turns, past=True)
            self._paint_live_button(cr, m, pc)
        else:
            controls["mic"] = m["mic_rect"]
            controls["send"] = m["send_rect"]
            self._paint_chat(cr, m, pc, self.turns, past=False)
            self._paint_composer(cr, m, pc)
        self.full_hit_rects = controls
        self._paint_full_topbar(cr, m, pc)

    def draw_full(self, _area, cr, width, height):
        if (width, height) != self.full_size:
            self.full_size = (width, height)
            self._tv_sized_for = None
        if self.full_anim <= 0.001 and not self.full_target:
            self._full_scroll_animating = False
            return
        reveal = ease_out_cubic(self.reveal)
        if reveal <= 0.001:
            return
        e = max(0.0, min(1.0, self.full_anim))
        fe = ease_out_cubic(e)
        pc = self._panel_colors()
        m = self._full_metrics(width, height)
        self._full_panel_rect = m["panel"]
        pxx, pyy, pww, phh, prad = m["panel"]

        # soft dim behind the floating phone-like panel
        scrim_alpha = 0.46 * smoothstep(0.0, 0.85, e) * reveal
        if scrim_alpha > 0.001:
            if pc["light"]:
                scrim_alpha *= 0.42
            rgba(cr, pc["scrim"], scrim_alpha)
            cr.rectangle(0.0, 0.0, float(width), float(height))
            cr.fill()

        card_x = (width - self.win_w) / 2.0 + self.mx
        card_y = height - 22.0 - self.win_h + self.my
        rx = lerp(card_x, pxx, fe)
        ry = lerp(card_y, pyy, fe)
        rw = lerp(self.card_w, pww, fe)
        rh = lerp(self.card_h, phh, fe)
        rad = lerp(self.card_radius, prad, fe)
        panel_alpha = smoothstep(0.0, 0.35, e) * reveal
        if fe > 0.2:
            shade_a = smoothstep(0.2, 0.9, fe) * reveal
            rounded_rect(cr, rx - 16.0, ry + 2.0, rw + 32.0, rh + 32.0, rad + 16.0)
            rgba(cr, pc["scrim"], 0.20 * shade_a)
            cr.fill()
            rounded_rect(cr, rx - 6.0, ry - 1.0, rw + 12.0, rh + 12.0, rad + 6.0)
            rgba(cr, pc["scrim"], 0.26 * shade_a)
            cr.fill()

        cr.save()
        rounded_rect(cr, rx, ry, rw, rh, rad)
        g = cairo.LinearGradient(0.0, ry, 0.0, ry + rh)
        grad_stop(g, 0.0, pc["panel_top"], panel_alpha)
        grad_stop(g, 1.0, pc["panel_bottom"], panel_alpha)
        cr.set_source(g)
        cr.fill_preserve()
        rgba(cr, mix(pc["border"], pc["text"], 0.06), 0.95 * panel_alpha)
        cr.set_line_width(1.0)
        cr.stroke()
        cr.restore()

        # Brand light inside the panel: a warm coral/gold glow from the
        # top-right, magenta on the left and a teal wash along the bottom.
        if panel_alpha > 0.001 and fe > 0.35:
            wash = pc["wash"] * panel_alpha * smoothstep(0.35, 0.95, fe)
            cr.save()
            rounded_rect(cr, rx, ry, rw, rh, rad)
            cr.clip()
            sun_c = mix(pc["gold"], pc["accent"], 0.55)
            sx, sy = rx + rw * 0.94, ry + rh * 0.07
            g = cairo.RadialGradient(sx, sy, 0.0, sx, sy, max(rw * 0.95, 160.0))
            grad_stop(g, 0.0, sun_c, 0.22 * wash)
            grad_stop(g, 0.42, pc["accent"], 0.095 * wash)
            grad_stop(g, 1.0, pc["accent"], 0.0)
            cr.set_source(g)
            cr.rectangle(rx, ry, rw, rh)
            cr.fill()
            mx, my = rx + rw * 0.02, ry + rh * 0.46
            g = cairo.RadialGradient(mx, my, 0.0, mx, my, max(rw * 0.85, 150.0))
            grad_stop(g, 0.0, pc["magenta"], 0.115 * wash)
            grad_stop(g, 0.55, pc["magenta"], 0.045 * wash)
            grad_stop(g, 1.0, pc["magenta"], 0.0)
            cr.set_source(g)
            cr.rectangle(rx, ry, rw, rh)
            cr.fill()
            tx, ty = rx + rw * 0.22, ry + rh * 0.99
            teal = mix(pc["cyan"], pc["cyan_hi"], 0.32)
            g = cairo.RadialGradient(tx, ty, 0.0, tx, ty, max(rw * 0.95, 160.0))
            grad_stop(g, 0.0, teal, 0.16 * wash)
            grad_stop(g, 0.50, pc["cyan"], 0.055 * wash)
            grad_stop(g, 1.0, pc["cyan"], 0.0)
            cr.set_source(g)
            cr.rectangle(rx, ry, rw, rh)
            cr.fill()

            # Faint contour-wave ridges echo the sunset print on the card.
            rt = self.ridge_phase
            ink_bot = mix(pc["panel_bottom"], (5, 4, 10), 0.35)
            self._paint_ridge(
                cr, rx, ry, rw, rh, 0.845, 4.0, 0.95, 0.6, rt * 0.16,
                mix(pc["cyan"], pc["panel"], 0.72), ink_bot,
                0.10 * wash, 0.26 * wash,
                line_color=mix(pc["cyan_hi"], pc["gold"], 0.28),
                line_alpha=0.09 * wash,
            )
            self._paint_ridge(
                cr, rx, ry, rw, rh, 0.905, 3.4, 1.12, 2.1, rt * 0.21,
                mix(pc["magenta"], pc["panel"], 0.74), ink_bot,
                0.10 * wash, 0.30 * wash,
                line_color=mix(pc["gold"], pc["accent"], 0.40),
                line_alpha=0.085 * wash,
                echoes=((2.6, 0.38, 0.8),),
            )
            self._paint_ridge(
                cr, rx, ry, rw, rh, 0.968, 2.6, 1.30, 4.2, rt * 0.25,
                mix(pc["panel_bottom"], (0, 0, 0), 0.08),
                mix(pc["panel_bottom"], (0, 0, 0), 0.32),
                0.48 * wash, 0.74 * wash,
                line_color=mix(pc["gold"], pc["accent"], 0.35),
                line_alpha=0.07 * wash,
            )
            self._paint_panel_sun(
                cr,
                rx,
                ry,
                rw,
                rh,
                pc,
                smoothstep(0.35, 0.95, fe) * panel_alpha,
            )
            cr.restore()

        content_alpha = smoothstep(0.62, 0.98, e) * reveal
        if content_alpha > 0.001:
            cr.save()
            rounded_rect(cr, rx, ry, rw, rh, rad)
            cr.clip()
            cr.push_group()
            self.paint_full_content(cr, width, height, m, content_alpha)
            cr.pop_group_to_source()
            cr.paint_with_alpha(content_alpha)
            cr.restore()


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
