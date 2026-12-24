"""Tiny synthesized UI chimes for Freedive (non-blocking, best effort).

Notes are generated as short decaying tones, cached as small WAV files, and
played through paplay or pw-play. Nothing here is required for a session to
work: every failure is swallowed.
"""
from __future__ import annotations

import array
import contextlib
import math
import os
import shutil
import subprocess
import tomllib
import wave
from pathlib import Path

SOUND_SILENT = os.environ.get("FREEDIVE_OVERLAY_SILENT", "").lower() not in (
    "",
    "0",
    "false",
    "no",
)

_SPECS = {
    # kind: (duration_s, [(start_s, frequency_hz, amplitude, decay_tau), ...])
    "open": (
        0.26,
        [
            (0.0, 587.33, 0.16, 0.065),
            (0.045, 880.0, 0.13, 0.085),
            (0.05, 1760.0, 0.035, 0.045),
        ],
    ),
    "close": (
        0.24,
        [
            (0.0, 880.0, 0.12, 0.055),
            (0.038, 587.33, 0.15, 0.08),
            (0.04, 1174.7, 0.025, 0.04),
        ],
    ),
    "pause": (0.13, [(0.0, 440.0, 0.11, 0.05)]),
    "resume": (0.15, [(0.0, 659.25, 0.11, 0.06)]),
}
_FILES: dict[str, Path] = {}

# A little silence in front of every chime gives a suspended PipeWire/Pulse
# sink (or a cold Bluetooth link) time to wake up before the first note, so
# the very first toggle is not swallowed. Bump the version to refresh cache.
_LEAD_SILENCE = 0.16
_CACHE_VERSION = 2


def overlay_config_path() -> Path:
    """Locate ~/.config/freedive/overlay.toml (or the legacy config)."""
    override = os.environ.get("FREEDIVE_OVERLAY_CONFIG") or os.environ.get(
        "GEMINI_LIVE_OVERLAY_CONFIG"
    )
    if override:
        return Path(override)
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    current = Path(base) / "freedive" / "overlay.toml"
    legacy = Path(base) / "gemini-live" / "overlay.toml"
    if current.exists():
        return current
    return legacy if legacy.exists() else current


def sound_enabled(path: Path | None = None) -> bool:
    """Whether UI sounds are allowed by the environment and overlay.toml."""
    if SOUND_SILENT:
        return False
    cfg_path = path or overlay_config_path()
    raw: dict = {}
    with contextlib.suppress(Exception):
        if cfg_path.exists():
            with open(cfg_path, "rb") as handle:
                data = tomllib.load(handle)
                if isinstance(data, dict):
                    raw = data
    return bool(raw.get("sound", True))


def _sound_path(kind: str) -> Path | None:
    cached = _FILES.get(kind)
    if cached is not None and cached.exists():
        return cached
    spec = _SPECS.get(kind)
    if spec is None:
        return None
    cache = (
        Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
        / "freedive"
        / "sounds"
    )
    path = cache / f"{kind}.v{_CACHE_VERSION}.wav"
    if not path.exists():
        duration, notes = spec
        rate = 44100
        lead = int(_LEAD_SILENCE * rate)
        frames = lead + int(duration * rate)
        pcm = array.array("h", [0] * lead)
        fade = int(0.006 * rate)
        for n in range(lead, frames):
            t = (n - lead) / rate
            value = 0.0
            for start, freq, amp, tau in notes:
                local = t - start
                if local < 0:
                    continue
                env = (1.0 - math.exp(-local / 0.004)) * math.exp(-local / tau)
                # Mostly pure chime tone with a touch of second harmonic.
                value += amp * env * (
                    math.sin(2.0 * math.pi * freq * local)
                    + 0.16 * math.sin(4.0 * math.pi * freq * local)
                )
            if n >= frames - fade:
                value *= max(0.0, (frames - n) / fade)
            pcm.append(int(max(-1.0, min(1.0, value)) * 32767))
        try:
            cache.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{kind}.{os.getpid()}.tmp")
            with wave.open(str(tmp), "wb") as handle:
                handle.setnchannels(1)
                handle.setsampwidth(2)
                handle.setframerate(rate)
                handle.writeframes(pcm.tobytes())
            tmp.replace(path)
        except Exception:
            return None
    _FILES[kind] = path
    return path


def play(kind: str, enabled: bool = True) -> None:
    """Play a short soft chime without blocking the caller."""
    if not enabled or SOUND_SILENT:
        return
    path = _sound_path(kind)
    if path is None:
        return
    player = shutil.which("paplay") or shutil.which("pw-play")
    if not player:
        return
    with contextlib.suppress(Exception):
        subprocess.Popen(
            [player, str(path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
