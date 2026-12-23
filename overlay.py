#!/usr/bin/env python3
"""Floating voice HUD for Freedive (GTK4 + gtk4-layer-shell + Cairo).

The Freedive session process launches this on the Wayland desktop and feeds
it newline-delimited JSON on stdin:

  {"type":"state","name":"connecting|listening|working|ended","tool":"..."}
  {"type":"level","mic":0.0,"out":0.0}
  {"type":"transcript","user":"...","gemini":"..."}
  {"type":"annotation","x":400,"y":300,"label":"Save button"}

Visual design:
  * Collapsed by default: a small circular glass orb at bottom-center that
    reacts to your mic and Gemini's voice.
  * Click the orb to morph it open into the full chat card (live transcript,
    status, and an on-screen stop button). Click the orb again to collapse.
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
CARD_RADIUS = 30.0
ORB_RAIL_X = 52.0
TEXT_LEFT_REL = 104.0
TEXT_RIGHT_PAD = 20.0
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


DEBUG = bool(os.environ.get("FREEDIVE_OVERLAY_DEBUG") or os.environ.get("GEMINI_OVERLAY_DEBUG"))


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
        self.last_level = time.monotonic()
        self.t = 0.0
        self.last_frame = 0
        self.reveal = 0.0
        self.leaving = False
        self.leave_started = 0.0
        self.paused = False
        self.spin_phase = 0.0
        self.ripple_phase = 0.0
        self.bar_phase = 0.0
        self.wave_phase = 0.0
        self.work_phase = 0.0
        self.breath_phase = 0.0
        self.orb_hover = 0.0
        self.state_kind = "connecting"
        self._color_ready = False
        self.cur_color = (220.0, 220.0, 220.0)
        self._last_size = (0, 0)

        # Collapsed circle by default; click to morph open into the chat card.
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
        # The collapsed glass button and inner orb stay compact; a smaller
        # collapsed button leaves more of the desktop clear around the HUD.
        self.collapsed_r = max(22.0, min(28.0, self.card_h * 0.24))
        self.collapsed_center = (
            self.win_w / 2.0,
            self.my + self.card_h - self.collapsed_r,
        )
        self.collapsed_orb_r = max(10.0, min(12.5, self.card_h * 0.105))
        # Larger, easier-to-read orb inside the open chat card.
        self.orb_visual_r = max(17.0, min(20.0, self.card_h * 0.17))
        self.orb_r = lerp(self.collapsed_orb_r, self.orb_visual_r, self.expand)
        self.orb_rel_x = ORB_RAIL_X
        self.orb_rel_y = self.card_h * 0.40
        self.orb_expanded = (self.mx + self.orb_rel_x, self.my + self.orb_rel_y)
        self.pause_center = (
            self.mx + self.card_w - PAUSE_FROM_RIGHT,
            self.my + CONTROL_TOP_REL,
        )
        self.stop_center = (
            self.mx + self.card_w - STOP_FROM_RIGHT,
            self.my + CONTROL_TOP_REL,
        )
        self.text_left = self.mx + TEXT_LEFT_REL
        self.text_right = self.mx + self.card_w - TEXT_RIGHT_PAD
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
            # Only the orb, pause and stop buttons take pointer input; the
            # glass card itself stays click-through so the app behind works.
            ox, oy = self.orb_expanded
            half = 36.0
            region = cairo.Region(
                cairo.RectangleInt(
                    int(ox - half), int(oy - half), int(half * 2), int(half * 2)
                )
            )
            for (bx, by), radius in (
                (self.pause_center, 15.0),
                (self.stop_center, 15.0),
            ):
                region.union(
                    cairo.Region(
                        cairo.RectangleInt(
                            int(bx - radius),
                            int(by - radius),
                            int(radius * 2),
                            int(radius * 2),
                        )
                    )
                )
        else:
            cx, cy = self.collapsed_center
            half = self.collapsed_r + 4.0
            region = cairo.Region(
                cairo.RectangleInt(
                    int(cx - half), int(cy - half), int(half * 2), int(half * 2)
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
        # Leave the glass card itself out of the catcher's input region so its
        # body stays click-through; every other pixel dismisses the card.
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

    def orb_center(self):
        e = self.expand
        c = self.collapsed_center
        x = self.orb_expanded
        return (lerp(c[0], x[0], e), lerp(c[1], x[1], e))

    def stop_hit(self, x, y):
        return math.hypot(x - self.stop_center[0], y - self.stop_center[1]) <= CONTROL_RADIUS + 1.5

    def pause_hit(self, x, y):
        return math.hypot(x - self.pause_center[0], y - self.pause_center[1]) <= CONTROL_RADIUS + 1.5

    def on_pressed(self, _gesture, _n_press, x, y):
        dbg("pressed", round(x, 1), round(y, 1), "expanded", self.expanded_target)
        if self.leaving:
            return
        if not self.expanded_target:
            cx, cy = self.collapsed_center
            if math.hypot(x - cx, y - cy) <= self.collapsed_r + 4.0:
                self.set_expanded(True)
            return
        if self.stop_hit(x, y):
            self.stop_session()
            return
        if self.pause_hit(x, y):
            self.toggle_pause()
            return
        ox, oy = self.orb_center()
        if math.hypot(x - ox, y - oy) <= 34.0:
            self.set_expanded(False)

    def stop_session(self):
        dbg("stop_session")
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
        if not self.demo:
            with contextlib.suppress(Exception):
                os.kill(os.getppid(), signal.SIGUSR1)

    def on_motion(self, _controller, x, y):
        self.mouse = (x, y)
        ox, oy = self.orb_center()
        hover_orb = math.hypot(x - ox, y - oy) <= (34.0 if self.expanded_target else self.collapsed_r + 3.0)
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
        if self.out > 0.035:
            return "speaking"
        if self.mic > 0.035:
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
        # Advance animation phases cumulatively (never multiply absolute time
        # by a changing speed; that made the old orb jump as volume changed).
        mic_e = min(1.0, self.mic * 1.1)
        out_e = min(1.0, self.out * 1.15)
        energy = max(mic_e, out_e)
        motion = self.motion
        self.breath_phase += dt * 1.05 * motion
        self.spin_phase += dt * (0.22 + 0.10 * energy) * motion
        self.ripple_phase += dt * (0.20 + 0.10 * max(mic_e, out_e)) * motion
        self.bar_phase += dt * (2.2 + 4.2 * mic_e) * motion
        self.wave_phase += dt * (1.5 + 2.0 * out_e) * motion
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
            1.0 - math.exp(-dt * 14.0)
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
        self.orb_r = lerp(self.collapsed_orb_r, self.orb_visual_r, self.expand)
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

        out_energy = min(1.0, self.out * 1.15)
        mic_energy = min(1.0, self.mic * 1.1)
        energy = max(out_energy, mic_energy)
        base = self.cur_color
        a1 = mix(base, (255, 255, 255), 0.05 + 0.09 * energy)
        a2 = mix(base, pal["bg"], 0.32 - 0.10 * energy)
        cr.push_group()
        self.paint_card(cr, geom, a1, a2, energy)
        # Content clipped to the morphing glass shape.
        x, y, w, h, rad, ox, oy = geom
        cr.save()
        rounded_rect(cr, x, y, w, h, rad)
        cr.clip()
        self.paint_orb(cr, ox, oy, base, energy, out_energy, mic_energy)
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
        r = self.collapsed_r
        x = lerp(cx - r, ex, e)
        y = lerp(cy - r, ey, e)
        w = lerp(r * 2.0, ew, e)
        h = lerp(r * 2.0, eh, e)
        rad = lerp(r, self.card_radius, e)
        ox = lerp(cx, self.orb_expanded[0], e)
        oy = lerp(cy, self.orb_expanded[1], e)
        return (x, y, w, h, rad, ox, oy)

    def paint_card(self, cr, geom, a1, a2, energy):
        x, y, w, h, rad, ox, oy = geom
        pal = self.palette
        light = pal["is_light"]

        # Soft drop shadow below the glass.
        shadow_alphas = (0.12, 0.06, 0.03) if light else (0.24, 0.13, 0.06)
        for i, alpha in enumerate(shadow_alphas):
            rounded_rect(
                cr, x - i * 2.0, y + 3.0 + i * 3.0, w + i * 4.0, h + i * 2.0, rad + i * 2.0
            )
            rgba(cr, (0, 0, 0), alpha)
            cr.fill()

        # Glass body.
        rounded_rect(cr, x, y, w, h, rad)
        grad = cairo.LinearGradient(0, y, 0, y + h)
        top, mid, bottom = pal["card_top"], pal["card_mid"], pal["card_bottom"]
        body_alpha = 0.94 if light else 0.965
        if pal.get("card_opacity") is not None:
            body_alpha = float(pal["card_opacity"])
        grad.add_color_stop_rgba(0.0, top[0] / 255, top[1] / 255, top[2] / 255, body_alpha)
        grad.add_color_stop_rgba(0.55, mid[0] / 255, mid[1] / 255, mid[2] / 255, body_alpha)
        grad.add_color_stop_rgba(1.0, bottom[0] / 255, bottom[1] / 255, bottom[2] / 255, max(body_alpha, min(1.0, body_alpha + 0.01)))
        cr.set_source(grad)
        cr.fill()

        # Inner theme-colored aurora washes (clipped to shape).
        cr.save()
        rounded_rect(cr, x, y, w, h, rad)
        cr.clip()
        for cx, cy0, radius, color, alpha in (
            (ox, oy, 140.0, a1, 0.10 + 0.07 * energy),
            (x + w * 0.36, y + h / 2.0, max(40.0, w * 0.27), a2, 0.025),
            (x + w - 70.0, y + h, 140.0, a2, 0.03),
        ):
            radg = cairo.RadialGradient(cx, cy0, 0, cx, cy0, radius)
            radg.add_color_stop_rgba(0.0, color[0] / 255, color[1] / 255, color[2] / 255, alpha)
            radg.add_color_stop_rgba(1.0, color[0] / 255, color[1] / 255, color[2] / 255, 0.0)
            cr.set_source(radg)
            cr.rectangle(x, y, w, h)
            cr.fill()
        sheen = cairo.LinearGradient(0, y, 0, y + h * 0.55)
        sheen_alpha = 0.22 if light else 0.06
        sheen.add_color_stop_rgba(0.0, 1, 1, 1, sheen_alpha)
        sheen.add_color_stop_rgba(1.0, 1, 1, 1, 0.0)
        cr.set_source(sheen)
        cr.rectangle(x, y, w, h * 0.55)
        cr.fill()
        cr.restore()

    def paint_rim(self, cr, geom, a1, a2, energy):
        x, y, w, h, rad = geom[:5]
        pal = self.palette
        fg = pal["fg"]
        # Soft outer accent halo.
        for spread, alpha in ((3.0, 0.035), (7.0, 0.014)):
            rounded_rect(
                cr, x - spread / 2.0, y - spread / 2.0, w + spread, h + spread, rad + spread / 2.0
            )
            rgba(cr, a1, alpha * (0.7 + 0.6 * energy))
            cr.set_line_width(spread)
            cr.stroke()
        rim = cairo.LinearGradient(x, y, x + w, y + h)
        rim.add_color_stop_rgba(0.0, a1[0] / 255, a1[1] / 255, a1[2] / 255, 0.42)
        rim.add_color_stop_rgba(0.5, fg[0] / 255, fg[1] / 255, fg[2] / 255, 0.20 if pal["is_light"] else 0.10)
        rim.add_color_stop_rgba(1.0, a2[0] / 255, a2[1] / 255, a2[2] / 255, 0.34)
        rounded_rect(cr, x + 0.5, y + 0.5, w - 1.0, h - 1.0, max(1.0, rad - 0.5))
        cr.set_source(rim)
        cr.set_line_width(1.2)
        cr.stroke()

    def paint_orb(self, cr, cx, cy, base, energy, out_energy, mic_energy):
        """Minimal outlined circle with a small state icon (never a solid orb).

        Voice is shown with a simple equalizer only: teal while you talk,
        rose while Gemini talks. Everything else is a quiet line icon.
        """
        kind = self.state_kind
        pal = self.palette
        hover = 1.0 + 0.04 * self.orb_hover
        r = self.orb_r * hover

        # Barely-there tinted disc so the ring reads as glass, not a solid ball.
        rgba(cr, base, 0.055 + 0.035 * energy)
        cr.arc(cx, cy, r, 0, 2 * math.pi)
        cr.fill()
        rgba(cr, mix(base, pal["fg_primary"], 0.10), 0.88)
        cr.set_line_width(1.6)
        cr.arc(cx, cy, r, 0, 2 * math.pi)
        cr.stroke()

        icon = mix(base, (0, 0, 0) if pal["is_light"] else (255, 255, 255), 0.10 if pal["is_light"] else 0.22)

        if kind in ("hearing", "speaking"):
            # Equalizer bars — the only moving element, and only for voice.
            level = mic_energy if kind == "hearing" else out_energy
            phase = self.bar_phase if kind == "hearing" else self.wave_phase
            bars = 5
            spacing = r * 0.285
            total = spacing * (bars - 1)
            cr.save()
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.set_line_width(2.2)
            rgba(cr, icon, 0.94)
            for i in range(bars):
                bx = cx - total / 2.0 + i * spacing
                w1 = 0.5 + 0.5 * math.sin(phase * 0.95 + i * 1.22)
                w2 = 0.5 + 0.5 * math.sin(phase * 0.52 + i * 0.83 + 0.8)
                amp = max(0.16, w1 * 0.55 + w2 * 0.45)
                reach = (r - 7.0) * 0.78 * (0.35 + 0.65 * level)
                half = min(1.5 + amp * (0.9 + reach), r - 6.2)
                cr.move_to(bx, cy - half)
                cr.line_to(bx, cy + half)
                cr.stroke()
            cr.restore()
        elif kind == "listening":
            # Quiet outline microphone.
            cr.save()
            cr.set_line_width(1.7)
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            rgba(cr, icon, 0.90)
            rounded_rect(cr, cx - 2.8, cy - 8.2, 5.6, 10.2, 2.8)
            cr.stroke()
            cr.arc(cx, cy - 1.7, 6.3, 0.16 * math.pi, 0.84 * math.pi)
            cr.stroke()
            cr.move_to(cx, cy + 4.6)
            cr.line_to(cx, cy + 8.0)
            cr.stroke()
            cr.move_to(cx - 3.4, cy + 8.0)
            cr.line_to(cx + 3.4, cy + 8.0)
            cr.stroke()
            cr.restore()
        elif kind == "paused":
            bw, bh, gap = max(2.5, r * 0.16), r * 0.50, max(1.9, r * 0.13)
            rgba(cr, icon, 0.90)
            rounded_rect(cr, cx - gap - bw, cy - bh, bw, bh * 2.0, 1.0)
            cr.fill()
            rounded_rect(cr, cx + gap, cy - bh, bw, bh * 2.0, 1.0)
            cr.fill()
        elif kind == "ended":
            cr.arc(cx, cy, max(2.0, r * 0.13), 0, 2 * math.pi)
            rgba(cr, icon, 0.75)
            cr.fill()
        else:
            # Working / thinking / connecting: three quiet sequential dots.
            phase = self.work_phase * (1.45 if kind == "working" else 0.95)
            spacing = r * 0.32
            base_alpha = 0.32 if kind == "working" else 0.26
            for i in range(3):
                dx = cx + (i - 1) * spacing
                pulse = 0.5 + 0.5 * math.sin(phase - i * 0.95)
                rgba(cr, icon, base_alpha + 0.58 * pulse)
                cr.arc(dx, cy, max(1.45, r * 0.085), 0, 2 * math.pi)
                cr.fill()

    def status_label(self):
        kind = self.state_kind
        if self.paused or self.state == "paused" or kind == "paused":
            return "PAUSED"
        if self.state == "ended" or kind == "ended":
            return "ENDED"
        if self.state == "connecting":
            return "CONNECTING"
        if self.state == "working":
            label = TOOL_STATUS.get(
                self.tool,
                self.tool.replace("_", " ").upper()[:14] if self.tool else "WORKING",
            )
            return label or "WORKING"
        if kind == "speaking":
            return "SPEAKING"
        if kind == "hearing":
            return "HEARING YOU"
        if kind == "working":
            return "THINKING"
        return "LISTENING"

    def paint_text(self, cr, a1, a2, energy, geom):
        pal = self.palette
        fg = pal["fg_primary"]
        kind = self.state_kind
        text_x = self.text_left
        right = self.text_right
        text_w = right - text_x
        card_x, card_y, card_w, card_h = self.card

        # Compact status label lives under the orb in the left rail, so the
        # text column gets the full height of the card (no header row).
        status = self.status_label()
        l_layout = make_layout(cr, status, MONO_FONT, 9.0, Pango.Weight.BOLD)
        l_attrs = Pango.AttrList()
        l_attrs.insert(Pango.attr_letter_spacing_new(int(0.8 * Pango.SCALE)))
        l_layout.set_attributes(l_attrs)
        lw, lh = l_layout.get_pixel_size()
        label_x = self.orb_expanded[0] - lw / 2.0
        label_y = self.orb_expanded[1] + self.orb_visual_r + 9.0
        if kind in ("paused", "ended"):
            label_color = pal["fg_muted"]
            label_alpha = 0.92
        else:
            label_color = mix(self.cur_color, fg, 0.24)
            label_alpha = 0.95
        self.draw_text(cr, l_layout, label_x, label_y, label_color, label_alpha)

        # On-screen controls: pause/play and stop (the rest stays click-through).
        def draw_control_button(center, hovered):
            cx, cy = center
            bone = pal["accent"] if hovered else fg
            rgba(cr, bone, 0.20 if hovered else 0.06)
            cr.arc(cx, cy, CONTROL_RADIUS, 0, 2 * math.pi)
            cr.fill()
            if hovered:
                rgba(cr, pal["accent"], 0.55)
                cr.set_line_width(1.1)
                cr.arc(cx, cy, CONTROL_RADIUS, 0, 2 * math.pi)
                cr.stroke()
            return pal["accent"] if hovered else pal["fg_soft"]

        pause_color = draw_control_button(self.pause_center, self.hover_pause)
        px, py = self.pause_center
        rgba(cr, pause_color, 0.95)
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
        rgba(cr, stop_color, 0.95)
        cr.fill()

        # User line: compact, single-line, on the same row as the controls.
        uy = card_y + USER_TOP_REL
        user_x = text_x + 30.0
        user_right = self.pause_center[0] - CONTROL_RADIUS - 11.0
        user_w = max(60.0, user_right - user_x)
        if self.user_text:
            prefix = make_layout(cr, "You", UI_FONT, 12.0, Pango.Weight.SEMIBOLD)
            self.draw_text(cr, prefix, text_x, uy + 0.5, pal["fg_faint"], 0.95)
            u_text = self.user_text[: int(self.user_anim)]
            if u_text:
                u_layout = make_layout(
                    cr, u_text, UI_FONT, 12.0, Pango.Weight.NORMAL, width=user_w, wrap=False
                )
                self.draw_text(cr, u_layout, user_x, uy + 0.5, pal["fg_soft"], 0.95)
            rgba(cr, fg, 0.07)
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
                    self.draw_text(cr, g_layout, text_x, top_y, fg, 0.98)
                    cr.restore()
                else:
                    self.draw_text(cr, g_layout, text_x, top_y, fg, 0.98)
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
            self.draw_text(cr, p_layout, text_x, gy + 1.0, pal["fg_muted"], 0.86)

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
