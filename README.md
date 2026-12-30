# Freedive

**A quiet, voice-first assistant for your Linux desktop.**  
Tap a shortcut, talk naturally, and keep working. Freedive lives in a tiny glass orb at the bottom of the screen, opens into a streaming transcript when you need it, and gets out of the way when you click outside.

![Freedive planning a Friday trip across the Weekender, Terminal and Browser windows](docs/media/overview-poster.png)

## Demo

[Watch the overview](docs/media/overview.mp4) (51s, full screen). A title card opens onto a live take on the new HUD: Freedive answers a question, types a packing list into the Weekender window, fills the weather card from a Terminal lookup, points at the Save trip button, and opens a site in the Browser. A matching card with the bat mark closes the film.

https://github.com/user-attachments/assets/24ab1b87-6c37-4c30-9cfd-cc8680999c1a

## Why Freedive

- **One shortcut, a real conversation.** `Super + Alt + Space` (or `F12`) starts or ends a live voice session with Gemini.
- **A HUD that stays out of the way.** Collapsed, it is a small outlined orb. Click it to expand into a compact transcript card with pause/play and stop controls. Click outside to collapse.
- **Quiet, legible states.** A thin ring and tiny glyph for listening / paused / thinking, a five-bar equalizer while either side speaks, and no flashing or busy motion.
- **Readable streaming.** Transcript text reveals smoothly and long answers scroll without jumping.
- **Pause that really pauses.** `Super + Alt + P` freezes playback immediately and holds the conversation until you resume.
- **Optional desktop awareness.** With computer access enabled, Freedive can inspect the screen, point things out with on-screen annotations, type dictation into the focused window, and use shell/window tools.
- **Private by construction.** Instructions, memory, transcripts, logs and the API key live in a local-only `private/` directory that is ignored by git.

## States

![Freedive HUD states](docs/screenshots/gallery.png)

More detail: [annotation on screen](docs/screenshots/annotation.png). Individual PNGs live in [`docs/screenshots/`](docs/screenshots/).

## Requirements

- Linux on Wayland, with Hyprland for desktop tools and annotations
- PulseAudio/PipeWire-Pulse utilities (`parec`, `paplay`)
- GTK 4, `gtk4-layer-shell`, PyGObject, PyCairo, Pango (for the HUD)
- `wireplumber`, `wl-clipboard`, `wtype`, `grim`, `bash`
- Python 3.11+ and a [Gemini API key](https://aistudio.google.com/apikey)

On Arch Linux:

```bash
sudo pacman -S python python-gobject python-cairo gtk4 gtk4-layer-shell \
  pango libpulse pipewire-pulse wireplumber wl-clipboard wtype grim
```

## Install

```bash
git clone https://github.com/paudelsamir/freedive.git
cd freedive

# Python environment for the session process
uv venv .venv
uv pip install -r requirements.txt

# Local-only config and data (gitignored)
mkdir -p private && chmod 700 private
cp examples/config.env private/config.env
chmod 600 private/config.env
# edit private/config.env and set GEMINI_API_KEY=...

# Optional HUD customization
mkdir -p ~/.config/freedive
cp examples/overlay.toml ~/.config/freedive/overlay.toml

# Put the launcher on PATH
mkdir -p ~/.local/bin
ln -sf "$PWD/bin/freedive" ~/.local/bin/freedive
```

Without `uv`, use `python -m venv .venv && .venv/bin/pip install -r requirements.txt`.

Bind the shortcuts in Hyprland (`~/.config/hypr/bindings.lua` for Omarchy):

```lua
o.rebind("SUPER + ALT + SPACE", "Freedive voice chat (toggle)", "/home/USER/.local/bin/freedive toggle")
o.bind("F12", "Freedive voice chat (toggle)", "/home/USER/.local/bin/freedive toggle")
o.bind("SUPER + ALT + P", "Freedive voice chat (pause/resume)", "/home/USER/.local/bin/freedive pause")
```

## Commands

```text
freedive toggle   start a session, or end the running one
freedive start    start a live session
freedive stop     stop the running session
freedive pause    pause or resume the running session
freedive status   show whether a session is running
freedive last     print the newest saved transcript
```

Preview the HUD without an API key:

```bash
python3 overlay.py --demo
```

## Configuration

`private/config.env` (copy from [`examples/config.env`](examples/config.env)):

| Option | Purpose |
| --- | --- |
| `GEMINI_API_KEY` | Required Gemini API key (also reads `$GEMINI_API_KEY`) |
| `MODEL`, `VOICE` | Live model and voice name |
| `MIC_DEVICE`, `OUTPUT_DEVICE` | Optional PulseAudio device names |
| `SAVE_TRANSCRIPT` | Save conversations to `private/history/` |
| `COMPUTER_ACCESS` | **Opt-in.** Shell, pointer/keyboard, windows, clipboard and tools |
| `SCREEN_STREAM`, `SCREEN_FPS`, `MEDIA_RESOLUTION` | Live screen frame options |
| `SYSTEM_INSTRUCTION` | Your own persona prompt (stays local) |

`~/.config/freedive/overlay.toml` (copy from [`examples/overlay.toml`](examples/overlay.toml)) controls the HUD: `width`, `height`, `opacity`, `motion` and optional `accent`. Changes apply within about a second, no restart.

Freedive follows the active Omarchy theme palette when available and falls back to a built-in dark palette otherwise.

## Privacy

- `private/` is `chmod 700` and ignored by git. It contains `config.env` (API key and optional personal instructions), `memory.md`, `history/` transcripts, `session.log` and `background.log`.
- Set `COMPUTER_ACCESS=false` (the default) for a plain voice assistant with no screen access, shell, mouse/keyboard, window or clipboard tools.
- When computer access is enabled, Freedive can read screen frames and run commands on your machine. Review what you expose before enabling it.
- No data is sent anywhere except the Gemini Live API used for the conversation.

## Files

```text
app.py          session, audio, tools, CLI and history
overlay.py      GTK4 + Cairo floating HUD
bin/freedive    launcher
examples/       sanitized config templates
docs/           demo clip and screenshots
private/        local-only data (gitignored)
```
