# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

DeckPilot assigns scripts and apps to Elgato Stream Deck keys on Linux. The directory is called DeskPilot, but the app, command, service and config paths are all `deckpilot`.

## Commands

There is no build step, linter config or test suite.

```sh
./install.sh                              # install or upgrade for the current user (uses sudo for packages and the udev rule)
python3 deckpilot.py config               # GUI from source; needs tkinter and pillow
python3 deckpilot.py run                  # service from source; needs streamdeck, pillow and the hidapi library
systemctl --user restart deckpilot        # restart the installed service
journalctl --user -u deckpilot -f         # service log, including each key press
lsusb | grep 0fd9                         # check the deck is visible on USB
```

The installed service runs a copy, `~/.local/share/deckpilot/deckpilot.py`, using the venv beside it. Edits here have no effect on it until the file is copied over (or `install.sh` is rerun) and the service restarted; `install.sh` uses `enable --now`, which does not restart a service that is already running.

Stop the installed service (`systemctl --user stop deckpilot`) before running `run` from source, since both would try to open the same deck.

## Architecture

`deckpilot.py` is two separate processes, the service (`run_service`) and the Tk GUI (`run_gui`), that communicate only through files in `$XDG_CONFIG_HOME/deckpilot` (default `~/.config/deckpilot`):

- `config.json`: written by the GUI, polled by mtime every second by the service, which then repaints every key. Write it through `save_config`, which replaces it atomically so the service never reads a partial file.
- `device.json`: written by the service when decks connect, disconnect or are switched (see `describe` and `report`). The GUI takes the key layout from it and polls it for changes. Without it the GUI falls back to 3x5.

Things to know when changing it:

- `pages` is a list with one mapping per page, each keyed by the key index as a **string** (`"0"`), zero-based and row-major; the GUI displays it as index + 1.
- `load_config` turns the older single-page format (a top-level `buttons` mapping) into `pages`, so nothing else needs to know about it.
- A key with an `action` from `PAGE_ACTIONS` changes page instead of running a command. The page showing on the deck is service state, not config, and is independent of the page selected in the GUI.
- `draw_key` draws keys for both the deck and the GUI, so they always look the same.
- The service caches rendered key images per page and empties the cache when the config changes.
- Third-party and Tk imports are deliberately inside `run_service` and `run_gui`, so each mode runs without the other's dependencies.
- The GUI writes the whole config back on save, so anything that changes it there must call `sync()` first to pick up external edits. It also polls for them every second, except mid-drag.
- `text_color` is honoured by the service and the GUI tiles but has no field in the edit dialog. Saving a key carries over any property the dialog doesn't show, unless every dialog field is empty, in which case the whole entry is removed.
- `run_command` is shared by key presses and the GUI's Test button. It special-cases a bare path (executable, `.desktop` via `gtk-launch`, otherwise `xdg-open`) and passes anything else to a shell. Command output is discarded, so failures inside a command do not appear in the journal.
- After launching, `run_command` raises the app's window from a background thread (`raise_launched`). Wayland has no standard way to do this, so `CosmicWindows` speaks COSMIC's own toplevel protocols over the raw socket; on other desktops it fails to connect and launching carries on without it. Windows are matched by app ID, guessed from the command by `window_ids`.
- COSMIC draws a maximise button on every window, even fixed-size ones. On COSMIC the GUI therefore drops the system title bar and makes its heading into one (`X11Window`); the hint must be set before the window is first shown or COSMIC ignores it. Windows can still be maximised by keyboard, ignoring Tk's own request to undo it, so `stay_fixed` un-maximises through `CosmicWindows`.
- The service is started by systemd, so launched apps depend on the display variables `install.sh` imports with `systemctl --user import-environment`.
- One deck is used at a time: the one whose `id` (serial number, or USB path without one) matches `deck` in the config, else the first found. `find_decks` opens each newly connected deck once through `deck.device` to read its details, because `deck.open()` would start a reader thread that can interfere with opening it again.
- `run_gui` returns True when `device.json` shows a different deck or list of decks, and the window is then rebuilt with the new layout.
- Keys numbered from `key_count()` up are the Neo's touch buttons: they have no image, and an exception in `on_key` kills the library's reader thread, so every key stops responding.

The systemd unit, launcher script and `.desktop` entry are generated by heredocs in `install.sh`; there are no standalone copies. The entry is `Deckpilot.desktop` because the COSMIC dock finds an app's icon by matching the file name to the window class, and Tk always capitalises the class. The app icon is `deckpilot.svg`; `deckpilot.png` is rendered from it for the Tk window (`convert -background none deckpilot.svg PNG32:deckpilot.png`).
